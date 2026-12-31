# #4282: four of the seven tests this PR removed were removed with the methods they pin —
# `test_a_multi_source_point_prefers_the_source_that_has_an_entity`,
# `test_chain_keeps_a_stable_key_set_when_the_source_has_no_references_edge`,
# `test_reads_do_not_raise_when_the_raw_is_unreachable` — plus
# `test_the_read_path_filters_a_pre_existing_payload_bearing_source`, which pinned
# **TWO** drivers and only ONE of them left (see `tortoise/sdk_retired.py`). Its first
# half drove `get_provenance_chain` (deleted, so that half goes with the method); its
# second half drove `get_entity`, which SURVIVES (`sdk.py::TortoiseSDK.get_entity` →
# `_get_entity`, and its `:Source` payload filter is still live) — so that half is
# RE-AIMED onto `test_the_root_read_path_filters_a_pre_existing_payload_bearing_source`
# below, which already builds the legacy payload-bearing node.
# The surviving capture door is driven by the rest of this file under its private name
# `_capture_session`.
#
# ⛔ The other THREE were RESTORED (#10226 review, 2 × P1 + 1 × P2) because their drivers
# all SURVIVE and only the removal ledger said otherwise — the same "cut because it
# FAILED rather than because its SUBJECT died" error this branch already repaired in
# `ead45ab15` / `e5349a85d`. `test_the_generic_route_cannot_clear_or_forge_the_absent_state`
# and `test_rebuild_does_not_replay_a_state_change_from_an_entity_mutation` drive
# `create_source` / `update_entity` / `_journal_entity_mutation` / `rebuild_all`; the
# tenant CLEAR/FORGE path and the `rawState` half of the `EntityMutated` replay rule were
# UNPINNED repo-wide at this head without them.
# `test_the_declaration_covers_every_in_tree_source_writer` lost only its LAST assertion to
# the deleted `get_provenance_chain`; the producers-drift invariant it exists for is
# re-aimed at the surviving reader below, and the filtered-read-bag half is recorded as
# UNPINNED rather than silently dropped.
"""#3998 — the absent-raw state is a FIRST-CLASS VALUE (D30 / #3919).

**Class B — mechanical architecture conformance.** The contract is already
decided, so these tests can be written first and fast. For every mechanical
test the two doctrine questions are answered in the test's own docstring:

    (1) what value makes this test fail?
    (2) does the fixture contain a row where that value is reachable?

The contract under test (issue #3998, verbatim):

    (1) a memory and its provenance are readable AND **correctly labelled**
        under **each of the three absent causes**;
    (2) **no read path raises** on an unreachable raw — the absent state is a
        **value, not an exception**;
    (3) the graph holds an **index entry, not a copy**, of the raw;
    (4) **0 raw payload bytes** retained in the graph for a hosted-elsewhere
        mode.

⛔ THE TRAP THIS FILE IS BUILT AROUND — the contract names **three** causes.
A suite that only ever exercises *"deleted"* looks green while two thirds of
the contract is unverified. So every cause-driven assertion here is driven by
the VOCABULARY ITSELF, and a test asserts the three are pairwise
**distinguishable**, not merely non-null. ``assert provenance is not None`` is
not a test of "correctly labelled".

⛔ THE RULING THIS FILE PINS (#3998, owner decision 2026-10-14, Option A):
  - deleting a memory is an **ACT**, recorded durably as a marker **bounded by
    an expiry policy** — record durably, do NOT record forever;
  - `offline` / `access_revoked` are **CONDITIONS, observed live, never
    stored**;
  - the deletion marker **carries an expiry policy**.
So `deleted` is driven through the WRITE path (`raw_state=`), and the two
observed causes are driven through the LIVE seam (`resolve_raw_availability` /
`raw_entry(..., observed=...)`). A stored `offline`/`access_revoked` (a row
written by an earlier head) is a legacy row and reads fail-closed.

⚠️ NOT COVERED (stated plainly, per the doctrine: silence is not acceptable):
  - **lazy detection** — nothing here probes a host or a credential to
    DISCOVER an absence. These tests cover the *recorded* act and the
    *observation seam*; the probe itself (issue decision #2, "who sets it, and
    when") is deliberately left to the caller, and is **not** implemented here.
  - **the marker DROP** — the expiry policy is tested (`RAW_DELETION_MARKER_TTL`,
    `deletion_marker_expires_at`, `is_deletion_marker_expired`) and the read is
    pinned NOT to resurrect past it, but no collection pass drops an expired
    marker: that drop must be a journalled act (a node-only removal would make
    `rebuild_all` replay the marker back, `live != replay`), so it is a later
    piece of work by construction, not an omission.
  - **the search-hit provenance block** (``search_engine.SearchHit.to_dict``) —
    it does not yet carry the raw state; that read path is **unmodified**.
  - ⚠️ **VALUE-level payload bounds — the honest residual of criterion (4).**
    The declared surface is CLOSED: no undeclared key, and so no spelling of a
    raw payload that nobody enumerated, can reach a ``:Source`` on any write
    path including journal replay. It does NOT bound the *values* of the
    declared metadata fields, so a caller that deliberately writes a body into
    ``title`` still stores it (pinned by
    ``test_declared_metadata_values_are_not_length_bounded_the_stated_residual``).
    A value policy for short metadata is a product decision this lane did not
    take. So criterion (4) is established at the **surface** level, not the
    **value** level, and that distinction is stated rather than blurred.

DB-lane (live FalkorDB under ``TORTOISE_DB_URI``) and embedded-safe.
"""
from __future__ import annotations

import hashlib
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.raw_state import (
    RAW_ABSENT_STATES,
    RAW_ACCESS_REVOKED,
    RAW_DELETED,
    RAW_DELETION_MARKER_TTL,
    RAW_DURABLE_STATES,
    RAW_OBSERVED_STATES,
    RAW_OFFLINE,
    RAW_PRESENT,
    RAW_STATE_AT_PROP,
    RAW_STATE_PROP,
    RAW_UNRECOGNISED,
    WRITABLE_RAW_STATES,
    RawState,
    deletion_marker_expires_at,
    is_deletion_marker_expired,
    is_valid_raw_state,
    raw_availability,
    raw_entry,
    raw_state_for,
    resolve_raw_availability,
    validate_raw_state,
)
from tortoise.sdk import TortoiseSDK

RAW_URL = "https://raw.example.com/conv/7"

#: The DECLARED ``:Source`` node-property surface (#3998, ``_SOURCE_EXTRA_PROPS``
#: + the fixed SET clauses). Written out HERE, explicitly, rather than derived
#: from the code: deriving it would let a new payload-carrying key enter the
#: allowlist and this test at the same instant, which is the failure the test
#: exists to catch.
ALLOWED_SOURCE_NODE_PROPS = frozenset({
    # identity
    "url", "id", "canonicalUrl", "urlAliases", "sourceKind", "externalId",
    # version
    "contentHash", "version", "ingestedAt", "updatedAt", "sourceDate",
    # #3644 (§4.6 window half): the CURRENT version's valid-time start,
    # written by `_upsert_source`'s fixed clause through the same hash-diff
    # gate as `version`/`updatedAt`. Added here DELIBERATELY, not derived —
    # the point of this list is that a new node property cannot enter the
    # declaration and this allowlist in the same unreviewed instant. The
    # declaration's other new key (`previousValidTo`) is deliberately ABSENT:
    # it is a journal fact on the `SourceVersioned` record and must never
    # appear on the node.
    "validFrom",
    # availability (#3998 — the third value on the record)
    "rawState", "rawStateAt",
    # the transient index-merge token (`_index_source_merge`)
    "__runId",
    # declared metadata
    "title", "format", "name", "team", "credibilityTier", "is_episodic",
    "sourcePath", "_searchText", "provenance_spans",
    # the session-capture writer (sdk._materialize_session_source)
    "sessionId", "capturedAt", "summary", "topics", "eventId",
    # the reliability cache (sdk.get_source_reliability) — an in-tree producer
    "reliability", "reliabilityComponents", "reliability_derived_at",
    # SKOS Type Scheme foreign keys (#15783)
    "kindConceptId", "genreConceptId",
    # #17492 copy-aware evidence dependence provenance (AD-3): explicit
    # structural origin coordinates + email headers + per-source speaker.
    "originEventId", "originSourceUrl", "messageId", "inReplyTo",
    "emailReferences", "speaker",
})


# ── fixtures ──────────────────────────────────────────────────────────────


def _ns() -> str | None:
    """Per-test server graph name under a URI (the #5012 fixture seam)."""
    return f"test_suite_{os.urandom(4).hex()}" if os.environ.get("TORTOISE_DB_URI") else None


@pytest.fixture
def sdk(tmp_path):
    """(sdk, events_dir) — journal wired, so rebuild is exercisable."""
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(os.path.join(str(tmp_path), "raw3998.db"),
                    namespace=_ns(),
                    event_log_path=str(events / "events.jsonl"))
    yield s, events
    s.close()


def _source_props(sdk, url: str = RAW_URL) -> dict:
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN properties(s)", params={"u": url}
    ).result_set
    assert rows, f"no :Source for {url}"
    return dict(rows[0][0])


def _memory(sdk, content: str = "a claim whose raw may be gone"):
    """A Point with a real ``extractedFrom`` edge to the raw's Source."""
    p = sdk._create_point("statement", content, extractedFrom=RAW_URL)
    return p["id"]


def _chain(sdk, point_id: str) -> dict:
    """The provenance chain for ONE point — read through the CONTAINER that absorbed
    the retired ``provenance`` door (#11609 Phase 2):
    ``check_confidence(claim_id, include_provenance=True)``.

    ⛔ The old public name no longer resolves (``sdk.provenance`` raises with its
    recorded destination named — #3836 (c) forbids an alias layer), so a test that
    called it would be asserting on a surface the product does not serve. The
    container returns the same chain (``{"confidence": …, "provenance": <chain>}``)
    whose ``raw`` block is still built by ``_raw_entry_for_point`` →
    ``raw_state.raw_entry``, which is what the #3998 assertions read.
    """
    # The chain is not an EP surface: the posterior gate is opted out, exactly as
    # `_check_confidence_provenance` (mcp_server) does the same for the live door.
    return sdk._check_confidence(point_id, include_provenance=True,
        require_calibration=False)['provenance']


def _raw(sdk, url: str = RAW_URL) -> dict:
    """The ``raw`` block as a READER sees it — through the confidence container's
    provenance chain, never by touching the node, so these assertions cannot pass by
    reading state the read path would not surface.

    ⚠️ #4282 deleted `get_provenance_chain` (one row per `(source, reference)`
    hop); the surviving reader returns ONE chain whose `raw` block is built by the
    same `_raw_entry_for_point` → `raw_state.raw_entry` builder, so a
    single-source assertion reads the same keys through `["raw"]`. The hop-shaped
    assertions that needed more than one row were removed with the reader.
    """
    chain = _chain(sdk, _memory(sdk))
    assert chain, "no provenance row — the read went silent"
    raw = chain.get("raw")
    assert raw, "no raw block on the chain — the read went silent"
    return raw


# ══════════════════════════════════════════════════════════════════════════
# 1. The RESOLVER — pure, never raises, never fails open
# ══════════════════════════════════════════════════════════════════════════


def test_three_causes_are_pairwise_distinguishable():
    """The whole deliverable: the three causes must be TELLABLE APART.

    ``deleted`` is permanent, ``offline`` is temporary, ``access revoked`` is a
    permissions fact. If they collapse to one "missing", the product says
    something false while every not-null assertion still passes.

    ⛔ The two vocabularies are separate on purpose (#3998 Option A):
    ``deleted`` is RECORDED (``raw_availability``), ``offline`` /
    ``access_revoked`` are OBSERVED (``raw_state_for``). This test drives each
    cause through the route the ruling gives it, so a cause that is neither
    recordable nor observable fails here rather than passing by accident.

    (1) FAILS when any two causes share a state, a label, a message, or a
        (permanent, retryable) pair — i.e. when a collapsed implementation
        returns "missing" for all three.
    (2) REACHABLE: all three constants exist and are each reachable through
        their sanctioned route, so the fixture holds a row for every cause.
    """
    seen = {
        RAW_DELETED: raw_availability({RAW_STATE_PROP: RAW_DELETED}),
        RAW_OFFLINE: raw_state_for(RAW_OFFLINE),
        RAW_ACCESS_REVOKED: raw_state_for(RAW_ACCESS_REVOKED),
    }
    assert set(seen) == set(RAW_ABSENT_STATES) == {
        RAW_DELETED, RAW_OFFLINE, RAW_ACCESS_REVOKED,
    }
    assert len({s.state for s in seen.values()}) == 3, "states collapsed"
    assert len({s.label for s in seen.values()}) == 3, "labels collapsed"
    assert len({s.message for s in seen.values()}) == 3, "messages collapsed"
    # The load-bearing distinction: permanence. A caller deciding whether to
    # retry reads THIS, and `deleted` must never be retryable.
    assert seen[RAW_DELETED].permanent is True
    assert seen[RAW_OFFLINE].permanent is False
    assert seen[RAW_ACCESS_REVOKED].permanent is False
    assert seen[RAW_OFFLINE].retryable is True
    assert seen[RAW_DELETED].retryable is False, "a deleted raw must not invite a retry"
    assert seen[RAW_ACCESS_REVOKED].retryable is False
    # The flag a caller actually branches on, and a genuine cross-check
    # against the present state. (`RAW_PRESENT not in seen` would be trivially
    # true — `seen` is keyed BY the causes — which is a test that cannot
    # fail; this asserts the distinction instead.)
    present = raw_availability(None)
    assert present.absent is False
    assert all(s.absent is True for s in seen.values())
    assert present.state not in {s.state for s in seen.values()}
    assert present.label not in {s.label for s in seen.values()}


def test_the_write_vocabulary_is_the_durable_acts_and_the_observed_ones_are_not(
):
    """The ruling's FIRST half, pinned exactly: only an ACT is recordable.

    (1) FAILS against the pre-ruling code, whose
        ``WRITABLE_RAW_STATES = (present, *RAW_ABSENT_STATES)`` admitted
        ``offline`` / ``access_revoked``. Restoring that composition reds this
        test.
    (2) REACHABLE: the constants exist and the refused values are passed below.
    """
    assert WRITABLE_RAW_STATES == RAW_DURABLE_STATES == (RAW_PRESENT, RAW_DELETED)
    assert RAW_OBSERVED_STATES == (RAW_OFFLINE, RAW_ACCESS_REVOKED)
    assert RAW_ABSENT_STATES == (RAW_DELETED, RAW_OFFLINE, RAW_ACCESS_REVOKED)
    for condition in RAW_OBSERVED_STATES:
        assert not is_valid_raw_state(condition), condition
        with pytest.raises(ValueError, match="observed live"):
            validate_raw_state(condition)


def test_a_stored_condition_is_a_legacy_row_and_fails_closed():
    """The ruling's SECOND half, on the read side: a stored condition is NOT
    honoured, because a condition is never stored.

    A deployment that ran an earlier head holds ``rawState='offline'`` rows.
    Reading one as ``offline`` would resurrect the stored-condition behaviour
    the ruling removed; reading it as ``present`` would fail OPEN. It reads
    ``unrecognised`` — absent — which is the stated fail-closed default for a
    value this build cannot interpret.

    (1) FAILS if ``_RECORDED_STATES`` is widened back to the whole vocabulary,
        or if the unknown-value branch fails open to PRESENT.
    (2) REACHABLE: both spellings are constructed as a legacy node would hold
        them.
    """
    for legacy in (RAW_OFFLINE, RAW_ACCESS_REVOKED):
        r = raw_availability({RAW_STATE_PROP: legacy})
        assert r.state == RAW_UNRECOGNISED, legacy
        assert r.absent is True, legacy
        assert r.state != RAW_PRESENT


def test_the_live_seam_derives_a_condition_never_reads_it():
    """The read resolver: record first, observation second — and the
    observation is the ONLY route to a condition.

    (1) FAILS if the resolver reads a condition from the record (then an
        observation would be unnecessary and the stored value would win), or if
        a recorded deletion can be overridden by a live observation — that is
        the un-deletion the ruling forbids.
    (2) REACHABLE: every branch below is constructed.
    """
    deleted = {RAW_STATE_PROP: RAW_DELETED, RAW_STATE_AT_PROP: "2026-10-01T00:00:00+00:00"}
    # 1. With no observation the record is returned as-is.
    assert resolve_raw_availability(deleted).state == RAW_DELETED
    assert resolve_raw_availability({}).state == RAW_PRESENT
    # 2. A live observation supplies the condition the record cannot hold.
    assert resolve_raw_availability({}, observed=RAW_OFFLINE).state == RAW_OFFLINE
    assert resolve_raw_availability({}, observed=RAW_ACCESS_REVOKED).state == RAW_ACCESS_REVOKED
    # 3. A RECORDED act WINS over any observation — including `present`.
    assert resolve_raw_availability(deleted, observed=RAW_PRESENT).state == RAW_DELETED
    assert resolve_raw_availability(deleted, observed=RAW_OFFLINE).state == RAW_DELETED
    # 4. An unrecognised record also wins (fail closed), and a hostile /
    #    unrecognised observation fails closed rather than open.
    assert resolve_raw_availability({"rawState": "banana"}, observed=RAW_PRESENT).state == RAW_UNRECOGNISED
    assert resolve_raw_availability({}, observed="banana").state == RAW_UNRECOGNISED
    assert resolve_raw_availability({}, observed=None).state == RAW_PRESENT
    # 5. The seam never raises, on the same hostile inputs the record resolver
    #    survives.
    for hostile in (object(), [1, 2], 3.5, b"offline"):
        assert resolve_raw_availability({}, observed=hostile).state == RAW_UNRECOGNISED


def test_the_deletion_marker_carries_a_bounded_expiry_policy():
    """The ruling's THIRD half: the marker carries an expiry policy.

    (1) FAILS if the marker has no bound (``deletion_marker_expires_at`` returns
        None for a stamped ``deleted`` row), or if the bound is not the named
        constant, or if a non-deletion row acquires one.
    (2) REACHABLE: a deletion row with a recorded instant is constructed, and
        the non-deletion controls are present.
    """
    assert isinstance(RAW_DELETION_MARKER_TTL, timedelta)
    assert timedelta(0) < RAW_DELETION_MARKER_TTL, (
        "an unbounded (non-positive) marker window is not an expiry policy"
    )
    stamp = "2026-10-01T00:00:00+00:00"
    marked = {RAW_STATE_PROP: RAW_DELETED, RAW_STATE_AT_PROP: stamp}
    expires = deletion_marker_expires_at(marked)
    assert expires is not None, "a stamped deletion marker carries no expiry"
    assert datetime.fromisoformat(expires) - datetime.fromisoformat(stamp) == (
        RAW_DELETION_MARKER_TTL
    ), "the bound is not the named policy constant"
    # A non-deletion row carries no marker, so no expiry.
    assert deletion_marker_expires_at({RAW_STATE_PROP: RAW_PRESENT,
                                       RAW_STATE_AT_PROP: stamp}) is None
    assert deletion_marker_expires_at({}) is None
    # A malformed marker is UNKNOWN, not expired — the safe direction.
    assert deletion_marker_expires_at({RAW_STATE_PROP: RAW_DELETED}) is None
    assert deletion_marker_expires_at(
        {RAW_STATE_PROP: RAW_DELETED, RAW_STATE_AT_PROP: "not-a-date"}) is None


def test_the_expiry_predicate_flips_exactly_at_the_window_edge():
    """The fake-clock seam (no sleeping): the predicate reports drop-eligibility
    strictly after the window, and a marker with no readable instant never
    reports expired.

    (1) FAILS if the comparison is inclusive at the instant (``>=``), or if a
        malformed marker is treated as expired — the direction that would let a
        drop resurrect a memory with no recorded deletion time.
    (2) REACHABLE: the boundary instants are computed from the constant.
    """
    stamp = datetime(2026, 10, 1, tzinfo=UTC)
    marked = {RAW_STATE_PROP: RAW_DELETED, RAW_STATE_AT_PROP: stamp.isoformat()}
    assert not is_deletion_marker_expired(marked, now=stamp)
    assert not is_deletion_marker_expired(
        marked, now=stamp + RAW_DELETION_MARKER_TTL - timedelta(seconds=1))
    assert not is_deletion_marker_expired(
        marked, now=stamp + RAW_DELETION_MARKER_TTL), "the edge instant is still inside"
    assert is_deletion_marker_expired(
        marked, now=stamp + RAW_DELETION_MARKER_TTL + timedelta(seconds=1))
    # No readable instant => never expired, whatever the clock says.
    assert not is_deletion_marker_expired(
        {RAW_STATE_PROP: RAW_DELETED}, now=stamp + timedelta(days=999))
    # A non-deletion row has no marker to expire.
    assert not is_deletion_marker_expired(
        {RAW_STATE_PROP: RAW_PRESENT, RAW_STATE_AT_PROP: stamp.isoformat()},
        now=stamp + timedelta(days=999))


def test_a_datetime_max_stamp_is_unfit_to_reason_on_and_never_raises():
    """A ``rawStateAt`` at ``datetime.max`` overflows ``stamp + TTL``. The
    marker is then UNFIT to reason on: expiry is UNKNOWN (``None``) and the
    predicate says NOT expired — the safe direction, and never a raise on a
    hostile foreign/legacy row.

    (1) FAILS if the window arithmetic raises ``OverflowError`` (the pre-fix
        behaviour), or if an unboundable stamp is reported as expired — the
        direction that would let a drop resurrect a memory.
    (2) REACHABLE: ``datetime.max`` is a real ISO-8601 stamp; the resolver is
        documented never to raise, and the read path must not either.
    """
    instant = datetime.max.replace(tzinfo=UTC)
    marked = {RAW_STATE_PROP: RAW_DELETED, RAW_STATE_AT_PROP: instant.isoformat()}
    assert deletion_marker_expires_at(marked) is None
    assert is_deletion_marker_expired(marked, now=instant) is False


def test_a_deletion_marker_is_still_honoured_past_its_window():
    """⛔ EXPIRED IS NOT RESURRECTED (the ruling's load-bearing safety property).

    The window authorises a LATER, JOURNALLED drop of the marker. It must never
    change what a read reports: a raw deleted 10 days + 1 second ago is still
    DELETED, because dropping the marker is a separate act and a node-only
    removal would make ``rebuild_all`` replay the marker straight back
    (``live != replay``). Reading ``expired`` as ``the raw is back`` is exactly
    the resurrection the ruling forbids.

    (1) FAILS if ``raw_availability``/``resolve_raw_availability`` consult the
        expiry, or if a live observation of ``present`` is allowed to override
        the recorded deletion once expired.
    (2) REACHABLE: the marker is genuinely past its window (asserted), so the
        test cannot pass by the marker being fresh.
    """
    stamp = datetime(2026, 10, 1, tzinfo=UTC)
    marked = {RAW_STATE_PROP: RAW_DELETED, RAW_STATE_AT_PROP: stamp.isoformat()}
    long_after = stamp + RAW_DELETION_MARKER_TTL + timedelta(days=30)
    assert is_deletion_marker_expired(marked, now=long_after), "fixture is not expired"

    assert raw_availability(marked).state == RAW_DELETED
    assert raw_availability(marked).permanent is True
    assert resolve_raw_availability(marked).state == RAW_DELETED
    # A probe that says the raw is reachable must NOT un-delete it.
    assert resolve_raw_availability(marked, observed=RAW_PRESENT).state == RAW_DELETED


def test_no_recorded_state_reads_as_present():
    """The default is the SHAPE OF THE RECORD, not a stored string.

    ⚠️ ``""`` is deliberately NOT in this set — see
    ``test_empty_string_is_a_recorded_value_not_the_absence_of_one``.

    (1) FAILS if a source with no recorded state resolves absent, or if
        ``None``/``{}`` raise.
    (2) REACHABLE: ``{}`` is the exact shape every pre-#3998 :Source has —
        the whole existing corpus.
    """
    for empty in ({}, {RAW_STATE_PROP: None}, None):
        r = raw_availability(empty)
        assert r.state == RAW_PRESENT, empty
        assert r.absent is False
        assert r.permanent is False
    # A mapping that simply does not carry the key.
    assert raw_availability({"url": RAW_URL, "contentHash": "abc"}).state == RAW_PRESENT


def test_empty_string_is_a_recorded_value_not_the_absence_of_one():
    """``""`` is a value SOMEONE WROTE, so it is not "nothing recorded", and
    we cannot tell what it says — so it must not read as reachable.

    (1) FAILS for ``if value is None or value == "": return PRESENT`` (the
        first form of this code): an empty stored state then asserts the raw
        is reachable, contradicting the module's own fail-closed guarantee.
        The graph CAN hold ``""`` — unlike null, which Cypher removes.
    (2) REACHABLE: both spellings are constructed below.
    """
    assert raw_availability({"rawState": ""}).state == RAW_UNRECOGNISED
    assert raw_availability({"rawState": ""}).absent is True
    assert raw_availability("").state == RAW_UNRECOGNISED


def test_unrecognised_recorded_state_does_not_read_as_present():
    """ANTI-FAIL-OPEN guard. A recorded state we cannot interpret must not be
    reported as reachable.

    (1) FAILS for the natural-but-wrong ``d.get(key, PRESENT)``: a garbage
        value then reads as present, asserting a raw is reachable when the row
        plainly records that it is not.
    (2) REACHABLE: the value ``'banana'`` is constructed here, and a :Source
        written by a FUTURE build (or a hand-edited node) has exactly this
        shape.
    """
    for bad in ({"rawState": "banana"}, {"rawState": "DELETED"}, {"rawState": 7},
                {"rawState": ["deleted"]}, "banana", 7, [1, 2], object()):
        r = raw_availability(bad)
        assert r.state == RAW_UNRECOGNISED, f"{bad!r} -> {r.state}"
        assert r.absent is True, f"{bad!r} read as reachable"
    # ⛔ A stored CONDITION is in this class too now (#3998 Option A): a row
    # written by an earlier head holds `offline`/`access_revoked`, and reading
    # it as a condition would restore the stored-condition behaviour the ruling
    # removed. It is unrecognised — not `present` (fail open) and not the
    # condition itself.
    for legacy in RAW_OBSERVED_STATES:
        r = raw_availability({RAW_STATE_PROP: legacy})
        assert r.state == RAW_UNRECOGNISED, legacy
        assert r.absent is True, legacy


def test_resolver_never_raises_on_hostile_input():
    """Criterion (2) at the seam: the state is a VALUE, not an exception.

    (1) FAILS if the resolver propagates — e.g. ``props.get`` on a mapping
        whose ``get`` raises, or attribute access on ``object()``.
    (2) REACHABLE: ``Boom`` below raises from ``get``; it is constructed in
        the fixture.
    """
    class Boom(dict):
        def get(self, *_a, **_k):
            raise RuntimeError("hostile mapping")

    for hostile in (Boom(), object(), [1, 2], 3.5, {"rawState": Boom()}, b"deleted"):
        out = raw_availability(hostile)
        assert isinstance(out, RawState), hostile
        assert out.state in (RAW_PRESENT, RAW_UNRECOGNISED), hostile


def test_write_side_is_strict_on_every_invalid_value():
    """The mirror of the fail-closed read: a WRITER that passes a value outside
    the vocabulary is a caller bug, and is refused loudly — silently dropping a
    recorded absence is the exact failure #3998 closes.

    (1) FAILS if ``validate_raw_state`` is permissive (returns the value, or
        coerces it) — then the `pytest.raises` never fires.
    (2) REACHABLE: ``'banana'`` is passed below and must not be dropped.
    """
    for good in WRITABLE_RAW_STATES:
        assert validate_raw_state(good) == good
        assert is_valid_raw_state(good)
    # `unrecognised` is READ-side only, and a CONDITION is never recordable at
    # all (#3998 Option A) — the write boundary must refuse both.
    for bad in ("banana", "", None, 0, "missing", "unrecognised",
                *RAW_OBSERVED_STATES):
        assert not is_valid_raw_state(bad), bad
        with pytest.raises(ValueError):
            validate_raw_state(bad)
    # The refusal of a CONDITION says WHY, so a caller that tried to store a
    # condition is not left guessing (the message is load-bearing: it is the
    # only place the tenant learns the field cannot hold one).
    for condition in RAW_OBSERVED_STATES:
        with pytest.raises(ValueError, match="observed live"):
            validate_raw_state(condition)


# ══════════════════════════════════════════════════════════════════════════
# 2. Criteria (1) + (2) — the memory and its provenance, per cause
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("cause", RAW_ABSENT_STATES)
def test_memory_and_provenance_are_readable_and_labelled(sdk, cause):
    """Criterion (1), driven by the vocabulary so all three causes run.

    Each cause is driven through the route the #3998 Option A ruling gives it:
    ``deleted`` is RECORDED (so the SDK read path produces it end to end), and
    ``offline`` / ``access_revoked`` are OBSERVED live — the write is refused,
    no state is stored, and the entry is built from the live determination over
    the SAME node properties the SDK reader holds.

    (1) FAILS on a pre-#3998 build for the only reason that matters: the
        returned provenance carries NO raw state at all, so ``raw_state``
        cannot equal the cause. It also fails if two causes report the same
        value, if a condition is ever stored, or if the read raises/gives an
        empty chain.
    (2) REACHABLE: ``deleted`` is driven end-to-end through the SDK write +
        read path (the ``extractedFrom`` edge); the two conditions are driven
        through the live observation seam (``raw_entry(..., observed=cause)``)
        over the SAME node properties the SDK reader holds — they have no
        stored state to read back.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    pid = _memory(s)
    if cause == RAW_DELETED:
        s.register_source(RAW_URL, "conversation", raw_state=cause)
        raw = _chain(s, pid)["raw"]
    else:
        with pytest.raises(ValueError, match="observed live"):
            s.register_source(RAW_URL, "conversation", raw_state=cause)
        assert RAW_STATE_PROP not in _source_props(s), (
            "a CONDITION was STORED — the ruling says observed live, never stored"
        )
        raw = raw_entry(_source_props(s), observed=cause)

    # The memory itself stays readable — absence is not corruption.
    assert s._get_point(pid)["content"] == "a claim whose raw may be gone"
    assert raw["available"] is False
    assert raw["raw_state"] == cause
    assert raw["source_id"] == RAW_URL
    assert raw["content_hash"] == "h1", "the version anchor must survive absence"
    assert raw["label"] and raw["message"], "a cause must be SAYABLE"

    # And the causes are distinguishable THROUGH THE READ PATH, not just in
    # the pure resolver — this is the assertion the trap is about. Compared
    # against the resolved state for THIS cause, so a generic "missing" label
    # (the collapse the contract forbids) fails rather than passes.
    expected = raw_state_for(cause)
    assert raw["label"] == expected.label
    assert raw["message"] == expected.message
    assert raw["permanent"] == (cause == RAW_DELETED)
    assert raw["retryable"] == (cause == RAW_OFFLINE)


def test_the_three_causes_are_distinguishable_through_the_read_path(sdk):
    """The whole deliverable, asserted on the READ path rather than the pure
    resolver: the SAME memory under each cause must produce three different
    reports. A not-null check would pass for a collapsed "missing".

    ``deleted`` is read back through the SDK read path; the two conditions are
    read through the live seam over the same node. If any two agree on state,
    label, message, or ``(permanent, retryable)``, this reds.

    (1) FAILS if any two causes report the same state, label, message, or
        ``(permanent, retryable)`` pair.
    (2) REACHABLE: the deletion is written to the live Source and read back
        through the real ``extractedFrom`` edge; the conditions are observed
        over the node the reader holds.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    pid = _memory(s)
    # Observe the two conditions over a node the deletion marker has NOT
    # touched: a recorded ACT wins over any observation (asserted in
    # `test_the_live_seam_derives_a_condition_never_reads_it`), so the three
    # causes must be compared across a clean record.
    plain = _source_props(s)
    seen = {cause: raw_entry(plain, observed=cause) for cause in RAW_OBSERVED_STATES}
    s.register_source(RAW_URL, "conversation", raw_state=RAW_DELETED)
    seen[RAW_DELETED] = _chain(s, pid)["raw"]
    assert len({r["raw_state"] for r in seen.values()}) == 3
    assert len({r["label"] for r in seen.values()}) == 3
    assert len({r["message"] for r in seen.values()}) == 3
    assert len({(r["permanent"], r["retryable"]) for r in seen.values()}) == 3






def test_absence_is_preserved_by_a_later_upsert_that_carries_none(sdk):
    """The contentHash anchor rule, applied to availability: a re-upsert that
    carries NO state must not resurrect a raw that was deleted between the two
    writes.

    (1) FAILS for the naive ``SET s.rawState = $rawState`` on MATCH: a null
        clears the property, and the deletion is silently undone — the exact
        silent-loss failure #3998 exists to prevent.
    (2) REACHABLE: the second ``create_source`` below carries no ``raw_state``,
        which is the shape of every ordinary re-ingest.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    s.register_source(RAW_URL, "conversation", raw_state=RAW_DELETED)
    assert _source_props(s)[RAW_STATE_PROP] == RAW_DELETED

    s.register_source(RAW_URL, "conversation", contentHash="h1")  # no raw_state
    props = _source_props(s)
    assert props[RAW_STATE_PROP] == RAW_DELETED, "absence was wiped by a later write"
    assert props["contentHash"] == "h1"
    assert props["version"] == 1, "an anchorless re-upsert must not bump the version"


def test_present_is_the_documented_way_back(sdk):
    """A raw that returns must be sayable as returned — otherwise the state is
    write-only and the product can never un-say an absence.

    ⛔ The outbound state is the RECORDED deletion (a durable act), not a
    stored condition (#3998 Option A) — this is the only way back, and it is a
    recorded write like the absence it clears.

    (1) FAILS if a writer cannot move the state back to present.
    (2) REACHABLE: ``raw_state='present'`` below is one of WRITABLE_RAW_STATES.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1", raw_state=RAW_DELETED)
    assert _source_props(s)[RAW_STATE_PROP] == RAW_DELETED
    s.register_source(RAW_URL, "conversation", raw_state=RAW_PRESENT)
    props = _source_props(s)
    assert props[RAW_STATE_PROP] == RAW_PRESENT
    assert raw_availability(props).absent is False


def test_props_passthrough_cannot_set_or_clear_the_state(sdk):
    """The state is SERVER-MANAGED: the node-property spellings must not be
    settable through the open props passthrough, or a payload could silently
    overwrite (or clear) a recorded absence.

    ⚠️ ``raw_state=`` IS accepted — it is the SANCTIONED keyword route, not a
    loophole, and it is how a raw that came back is marked present (covered by
    ``test_present_is_the_documented_way_back``). What must be refused is the
    pass-through spelling, which is unvalidated and unversioned.

    (1) FAILS if ``rawState`` / ``rawStateAt`` arrive as plain payload keys.
    (2) REACHABLE: both spellings are passed below, and the stored absence is
        re-read after the refusals.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", raw_state=RAW_DELETED)
    for key in ("rawState", "rawStateAt"):
        with pytest.raises(ValueError):
            s.register_source(RAW_URL, "conversation", **{key: RAW_PRESENT})
    assert _source_props(s)[RAW_STATE_PROP] == RAW_DELETED, "props cleared the absence"


# ══════════════════════════════════════════════════════════════════════════
# 3. Criteria (3) + (4) — the INDEX ENTRY, and zero payload bytes
# ══════════════════════════════════════════════════════════════════════════


def test_graph_holds_an_index_entry_not_a_copy(sdk):
    """Criterion (3) and (4) together: the graph keeps identity + version +
    availability, and **0 raw payload bytes**, for a raw hosted elsewhere.

    ⛔ This test was DECORATIVE in its first form and was WRONG in its second,
    and both failures are the point of it.

    *Form 1* asserted the payload was absent while never handing a payload to
    the code, so it held for every implementation. *Form 2* enumerated the six
    spellings the SDK blocklist knew — i.e. it tested the implementation's own
    list, so it passed for any spelling nobody had thought of. Measured on the
    open passthrough: ``text``, ``snippet``, ``excerpt``, ``transcript``,
    ``bodyText``, ``rawText``, ``raw_text``, ``data``, ``blob``, ``bytes``,
    ``payloadText``, ``contentText``, ``content_text``, ``fullText``,
    ``full_text`` and a list-valued ``chunks`` ALL persisted the 2 KB body
    verbatim. A name blocklist cannot hold this.

    (1) FAILS if the closed :Source property surface
        (``_SOURCE_EXTRA_PROPS``) is removed — then every spelling in
        ``PAYLOAD_SPELLINGS`` lands on the node; or if ``ALLOWED_SOURCE_NODE_PROPS``
        stops being an accurate description of the declared surface.
    (2) REACHABLE: a >2 KB body is handed to the code under EVERY spelling
        below, through the real write path.
    """
    s, _events = sdk
    body = ("MEETING TRANSCRIPT — " + "the raw conversation body. " * 80).strip()
    assert len(body) > 2000
    digest = hashlib.sha256(body.encode()).hexdigest()

    # (a) the common spellings get a LOUD, actionable error.
    for key in ("content", "body", "raw", "payload", "raw_content", "rawContent"):
        with pytest.raises(ValueError):
            s.register_source(RAW_URL, "conversation", contentHash=digest, **{key: body})

    # (b) EVERY OTHER spelling is denied one layer down, by the closed surface.
    #     This is the half that does not depend on anyone having thought of the
    #     name — which is the only form the guarantee can take.
    for key in ("text", "snippet", "excerpt", "transcript", "bodyText",
                "rawText", "raw_text", "data", "blob", "bytes", "payloadText",
                "contentText", "content_text", "fullText", "full_text"):
        s.register_source(RAW_URL, "conversation", contentHash=digest, **{key: body})
    s.register_source(RAW_URL, "conversation", contentHash=digest, chunks=[body])

    # (c) the sanctioned route: identity + version + availability, no bytes.
    s.register_source(RAW_URL, "conversation", contentHash=digest, raw_state=RAW_DELETED,
                    title="Weekly sync", format="transcript")

    props = _source_props(s)
    assert props["url"] == RAW_URL
    assert props["contentHash"] == digest
    assert props[RAW_STATE_PROP] == RAW_DELETED
    assert props["format"] == "transcript", "a declared metadata prop must still persist"
    assert set(props) <= ALLOWED_SOURCE_NODE_PROPS, (
        "undeclared :Source properties reached the node: "
        f"{sorted(set(props) - ALLOWED_SOURCE_NODE_PROPS)}"
    )
    for key, value in props.items():
        assert body not in repr(value), f"{key} carries the raw payload"
        assert "the raw conversation body." not in repr(value), f"{key} carries fragments"


def test_the_raw_payload_guard_is_not_vacuous(sdk):
    """Contrast that keeps the guard above load-bearing: the refusal is the
    SDK route's own work (its message names the reason), and the refused call
    created nothing at all.

    (1) FAILS if the SDK guard is removed: the ``pytest.raises`` never fires.
    (2) REACHABLE: ``content`` is one of the six refused spellings.
    """
    s, _events = sdk
    with pytest.raises(ValueError, match="raw payload"):
        s.register_source(RAW_URL, "conversation", content="body bytes")
    assert not s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN count(s)", params={"u": RAW_URL}
    ).result_set[0][0]


def test_rebuild_does_not_re_materialise_a_payload_from_the_journal(sdk):
    """Review round 2, P1: the guard must hold on the REPLAY path, not only at
    write time. ``rebuild_all`` re-materialises ``SourceCreated`` through the
    same ``_upsert_source``, so a journal written while the passthrough was
    open would otherwise restore its payload on every rebuild — the documented
    recovery path re-creating the exact bytes AC4 forbids.

    (1) FAILS if the allowlist is enforced only in ``create_source``: the
        replayed event carries the payload straight past a write-time guard.
    (2) REACHABLE: the event below is emitted with the PRE-GUARD writer's exact
        shape (``SourceCreated`` carrying raw ``content``/``text``), which is
        what every deployment that ran the shipped writer holds in its journal.
    """
    s, events = sdk
    body = "PRE-GUARD PAYLOAD " + ("raw transcript body. " * 120)
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    s._emit_event("SourceCreated", id=RAW_URL, url=RAW_URL, sourceKind="conversation",
                  contentHash="h1", content=body, text=body)

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)

    props = _source_props(s)
    assert "content" not in props and "text" not in props, sorted(props)
    assert body not in repr(props), "the rebuild restored the raw payload"
    assert set(props) <= ALLOWED_SOURCE_NODE_PROPS, (
        f"undeclared props survived replay: {sorted(set(props) - ALLOWED_SOURCE_NODE_PROPS)}"
    )


def test_the_generic_entity_route_cannot_reach_a_source_with_a_payload(sdk):
    """Review round 3, P1: the closed surface was enforced only in
    `_upsert_source`, leaving the DOCUMENTED tenant route open. `update_entity`
    writes caller props with a live `SET n += $p` on every canonical label
    including `:Source`, and journals them — so the payload landed AND survived
    rebuild, falsifying the change's own claim.

    (1) FAILS if `_update_entity` does not consult the declared surface: the
        body lands on the node as `text`/`transcript`.
    (2) REACHABLE: the body is passed through the real tenant surface below.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    body = "UPDATE_ROUTE_PAYLOAD " + ("raw transcript. " * 150)
    # ⛔ `content`/`objectKind` ARE in this list, and that is the ruling-B case
    # (#3998): the D10 retirement is refused on EVERY `:Source`, not only a
    # document one, which OVERTURNED #5026's pinned precondition ("a
    # non-document `:Source` may legitimately carry `content` or `objectKind`",
    # `test_projection.py::test_5026_b6_promotion_scrubs_inherited_retired_fields`).
    # `RAW_URL` here is exactly such a non-document `:Source`
    # (`sourceKind="conversation"`), so this pins the new behaviour rather than
    # leaning on the document predicate. Its refusal comes from the D10/D30
    # guard (a different message than the closed-surface one below).
    for key in ("content", "objectKind"):
        with pytest.raises(ValueError, match="retired field"):
            s.update_knowledge(RAW_URL, **{key: body})
    for key in ("text", "transcript", "body"):
        with pytest.raises(ValueError, match="cannot be set on a :Source"):
            s.update_knowledge(RAW_URL, **{key: body})
    props = _source_props(s)
    assert "content" not in props and "objectKind" not in props, (
        "the generic entity route carried a retired field")
    assert body not in repr(props), "the generic entity route carried the payload"
    assert set(props) <= ALLOWED_SOURCE_NODE_PROPS
    # A DECLARED property is still updatable through the same route.
    s.update_knowledge(RAW_URL, format="transcript")
    assert _source_props(s)["format"] == "transcript"




# ══════════════════════════════════════════════════════════════════════════
# 1b. #5196 — the paths the fix was still one function away from
# ══════════════════════════════════════════════════════════════════════════

def test_the_root_read_path_filters_a_pre_existing_payload_bearing_source(sdk):
    """#5196, P1: the SAME pre-existing payload, read through the two shipped
    TOOLS. `_parse_node` filtered the CONNECTED nodes only, and `_resolve_root`
    returned `properties(n)` VERBATIM — so the ROOT handed the bytes straight
    back through `entityProfile` (MCP `tortoise_entity_profile`) and through
    `tortoise_traverse`, while `get_entity` withheld them.

    (1) FAILS if the root bag is the raw stored property map: `text` comes back
        (measured before the fix: a 2400-byte `text` returned on the root).
    (2) REACHABLE: the payload is written with raw Cypher, exactly as the
        pre-guard writer did, so the node genuinely holds it before the read.
    """
    from tortoise.navigation import entityProfile, tortoise_traverse

    s, _events = sdk
    body = "LEGACY_PAYLOAD " + ("old raw bytes. " * 150)
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) SET s.content=$b, s.text=$b",
        params={"u": RAW_URL, "b": body},
    )
    gname = s._get_proj().g.name

    prof = entityProfile(s._get_proj().db, gname, RAW_URL, hops=1)
    root = prof["entity"]
    assert "content" not in root and "text" not in root, sorted(root)
    assert body not in repr(prof), "entityProfile handed the raw payload back"
    # The filter must not eat the declared surface or the synthetic `type` key
    # (`type` is not a stored property, so it is set AFTER the filter).
    assert root.get("url") == RAW_URL and root.get("type") == "Source", root

    trav = tortoise_traverse(s._get_proj().db, gname, RAW_URL, max_hops=1)
    troot = trav["entity"]
    assert "content" not in troot and "text" not in troot, sorted(troot)
    assert body not in repr(trav), "tortoise_traverse handed the raw payload back"

    # The THIRD door onto the same node: the PRIMARY entity read (`sdk._get_entity`,
    # exposed as the MCP tool `tortoise_get_entity`), whose filter is the round-4 fix of
    # the same #5196 defect. #10226 review, P2: the assertion that pinned it was the
    # SECOND half of `test_the_read_path_filters_a_pre_existing_payload_bearing_source`,
    # and that test was removed for its FIRST half's driver (`get_provenance_chain`) —
    # so the removal took a live pin with it, and a regression that re-served the raw
    # payload bytes through `get_entity` passed CI green. Re-aimed here, on the node
    # this test already poisons.
    ent = s.get_entity(RAW_URL)
    assert "content" not in ent and "text" not in ent, sorted(ent)
    assert body not in repr(ent), "get_entity handed the raw payload back"
    # …and the filter must not eat the declared surface.
    assert ent.get("url") == RAW_URL and ent.get("contentHash") == "h1", ent


def test_an_undeclared_document_prop_is_persisted_but_never_served(sdk):
    """#5196, P1: the two contracts pinned together so neither can move alone.

    `create_document` is a CALLER PASSTHROUGH by design (#228 —
    `test_create_document_persists_arbitrary_props` pins it): an undeclared prop
    is WRITTEN and echoed back on the create return, because a create return is a
    write acknowledgement to the caller that performed the write. Reading is the
    opposite contract (#3998/D30): every read path filters through
    `_SOURCE_NODE_PROP_NAMES`. The defect was the ROOT bag, which bypassed the
    filter and served the bytes straight back — measured, a 2400-byte `text`
    returned through `entityProfile`.

    (1) FAILS on EITHER half: if the prop does not reach the node, or is missing
        from the create return, #228's passthrough was closed (a contract break,
        not a fix); if a read path serves it, the #3998 leak is back.
    (2) REACHABLE: both halves run through public routes (`create_document`,
        `entityProfile`, `tortoise_traverse`) against a real node.
    """
    from tortoise.navigation import entityProfile, tortoise_traverse

    s, _events = sdk
    body = "DOC_PROP " + ("payload bytes. " * 190)
    doc = s._create_document("doc-undeclared-5196", "note",
                            text=body, transcript=body, summary="kept")
    did = doc["id"]
    # Half 1 — #228: the prop lands on the node AND rides the create return,
    # which is a write acknowledgement, not a read.
    assert doc.get("text") == body, (
        "the create return dropped a prop the call had just written — #228's "
        "contract, which a filtered read of the node cannot serve"
    )
    rows = s._get_proj().g.query(
        "MATCH (n:Source {id:$i}) RETURN properties(n)", params={"i": did}
    ).result_set
    assert rows, "the document :Source was not written"
    assert dict(rows[0][0]).get("text") == body, "the prop did not reach the node"
    # Half 2 — #3998/D30: no READ path serves an undeclared prop, and the
    # declared metadata is still served (the filter is not a blanket denial).
    gname = s._get_proj().g.name
    prof = entityProfile(s._get_proj().db, gname, did, hops=1)
    assert body not in repr(prof), "entityProfile served the undeclared prop"
    assert "text" not in prof["entity"], sorted(prof["entity"])
    assert prof["entity"].get("summary") == "kept", sorted(prof["entity"])

    trav = tortoise_traverse(s._get_proj().db, gname, did, max_hops=1)
    assert body not in repr(trav), "tortoise_traverse served the undeclared prop"
    assert "text" not in trav["entity"], sorted(trav["entity"])


def test_a_bundle_item_cannot_set_the_raw_state(sdk):
    """`raw_state` is a DECLARED parameter of `create_source`, so a bundle item
    splats it onto the sanctioned keyword and never reaches `**props`, where
    `_sanitize_props` rejects it — the same shape as `_server_id`. Without a
    shape-time reject, the ingest bundle was the one route that could set (and
    clear) the absent-raw state.

    (1) FAILS if the bundle is ACCEPTED — acceptance means the state was set.
    (2) REACHABLE: the identical bundle without the key is accepted and writes
        the source, so the refusal is caused by the key and not by the bundle.
    """
    from tortoise.exceptions import BundleValidationError

    s, _events = sdk
    s._ingest({"sources": [{"url": RAW_URL, "sourceKind": "conversation"}]})
    assert _source_props(s).get(RAW_STATE_PROP) is None, (
        "the control bundle must not record a state"
    )

    for key in ("raw_state", "rawState", "rawStateAt"):
        bad = {"sources": [{"url": RAW_URL + "-" + key,
                            "sourceKind": "conversation", key: RAW_DELETED}]}
        with pytest.raises(BundleValidationError) as exc:
            s._ingest(bad)
        assert any(key in v["message"] for v in exc.value.violations), (
            f"{key} was not named in the violation: {exc.value.violations}"
        )


def test_a_state_carrying_recheck_is_repeat_safe(sdk):
    """`rawStateAt` is minted on EVERY state-carrying call and was compared in
    `_source_payload_is_noop`, so a re-check that found the SAME state looked
    "changed" — the journal grew by one per identical re-check (measured
    before: +5 for five repeats) while the no-state control appended 0.

    (1) FAILS if the journal grows across the repeats: §9.6 bounds a version at
        "three timestamps and a hash", so a no-op re-check must not be one.
    (2) REACHABLE: the state is genuinely written first (asserted +1), so this
        cannot pass by the state never being recorded at all.
    """
    s, events = sdk

    def _records() -> int:
        return sum(
            1 for p in sorted(events.glob("*.jsonl"))
            for line in p.read_text().splitlines() if line.strip()
        )

    s.register_source(RAW_URL, "document", contentHash="h0")
    n0 = _records()
    s.register_source(RAW_URL, "document", contentHash="h0", raw_state=RAW_DELETED)
    n1 = _records()
    assert n1 == n0 + 1, "the state change must ride the journal"
    assert _source_props(s)[RAW_STATE_PROP] == RAW_DELETED

    for _ in range(5):
        s.register_source(RAW_URL, "document", contentHash="h0",
                        raw_state=RAW_DELETED)
    assert _records() == n1, (
        "a state-carrying re-check that found the same state still appended a "
        "journal record — the re-check is not repeat-safe"
    )


def test_the_raw_reference_is_deterministic_for_a_multi_source_point(sdk):
    """`_raw_entry_for_point` ran `RETURN properties(src) LIMIT 1` with NO
    `ORDER BY`, so for a Point with more than one `extractedFrom` source the
    answer was ENGINE order — unspecified. Measured before the fix: with
    `a.example.com` and `b.example.com` linked, the HIGHER key won; the order
    is now pinned to the source's identity.

    (1) FAILS if the chosen source is not the lowest identity key, i.e. if the
        choice is left to the engine again.
    (2) REACHABLE: the fixture links TWO sources, so the choice is genuinely
        ambiguous (asserted, so a one-source fixture cannot pass vacuously).
    """
    s, _events = sdk
    a = "https://a.test/order-5196"
    b = "https://b.test/order-5196"
    # Insert in REVERSE identity order — an unambiguous fixture only proves
    # nondeterminism when the engine's natural order is a WRONG answer.
    s.register_source(b, "document")
    s.register_source(a, "document")
    pt = s._create_point("statement", "body", extractedFrom=[b, a])
    pid = pt["id"]
    s._get_proj()._link_source(pid, [b, a], label="Source")

    linked = sorted(
        r[0] for r in s._get_proj().g.query(
            "MATCH (p:Point {id:$p})-[:extractedFrom]->(src:Source) "
            "RETURN src.url", params={"p": pid}).result_set
    )
    assert linked == [a, b], f"the fixture is not ambiguous: {linked}"

    seen = {s._raw_entry_for_point(pid)["source_id"] for _ in range(5)}
    assert len(seen) == 1, f"the raw reference varies between calls: {seen}"
    assert seen == {a}, f"expected the lowest identity key {a!r}, got {seen}"


@pytest.fixture
def capture_jar_count(sdk, no_provider_keys, monkeypatch, tmp_path):
    """#16236. Supply the proposed statement offline. Use real capture and storage."""
    from tortoise import extractor_v2

    s, _events = sdk
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")

    def propose(_model, conversation, *, session_id, **kwargs):
        quote = conversation[0]["content"]
        claim = dict(content=quote, pointKind="statement", source_turn_id=0, quote=quote)
        return extractor_v2.execute_embed(
            {"points": [claim]}, {"points": []}, session_id=session_id,
            edus=extractor_v2._edus_from_conversation(conversation))

    monkeypatch.setattr(extractor_v2, "extract_session_v2", propose)

    def capture(session_id, count):
        words = f"Each crate of river pears contains {count} jars."
        result = s.ingest_knowledge(
            session_id=session_id, conversation=[{"role": "user", "content": words}])
        assert result["ok"], result
        point, = result["points"]
        return point["id"]

    return capture


@pytest.mark.parametrize("first,second", [("amber", "violet"), ("violet", "amber")])
def test_captured_correction_preserves_both_conversations_and_their_versions(
        sdk, capture_jar_count, first, second):
    """Transferring links must neither replace the correction's source nor lose history."""
    s, _events = sdk
    old = capture_jar_count(first, 24)
    new = capture_jar_count(second, 28)
    versions = {sid: _source_props(s, f"session:{sid}")["contentHash"] for sid in (first, second)}
    assert versions[first] and versions[second] and versions[first] != versions[second]

    result = s.supersede_knowledge(old, new)
    assert result["invalidated"] and result["edges_transferred"]
    for pid, sid, count in ((new, second, 28), (old, first, 24)):
        chain = _chain(s, pid)
        assert s.get_entity(pid)["quote"] == f"Each crate of river pears contains {count} jars."
        raw = chain.get("raw")
        assert raw and raw["available"] is True, chain
        assert (raw["source_id"], raw["content_hash"]) == (f"session:{sid}", versions[sid])


def test_captured_correction_withholds_unverified_conversations(sdk, capture_jar_count):
    """A changed version cannot fall back to the transferred chat, even if it sorts first."""
    s, _events = sdk
    old = capture_jar_count("amber", 24)
    new = capture_jar_count("violet", 28)
    s.supersede_knowledge(old, new)
    original_source = _source_props(s, "session:amber")
    correcting_source = _source_props(s, "session:violet")
    changed = hashlib.sha256(b"different conversation").hexdigest()
    s.register_source("session:violet", "agentSession", contentHash=changed)

    correction = _chain(s, new)
    raw = correction["raw"]
    assert raw["available"] is False and raw["message"]
    assert raw.get("raw_state") not in (RAW_PRESENT, *RAW_ABSENT_STATES)
    # Make the original a restricted hybrid. Its stored origin cannot grant access.
    proj = s._get_proj()
    proj.g.query("MATCH (p:Point {id:$id}) SET p:Source", params={"id": old})
    history = _chain(s, old)
    assert not history["point"].get("content")
    for entry in (raw, history.get("raw") or {}):
        assert not entry.get("source_id") and not entry.get("content_hash")
    for private in ("amber", "violet", original_source["id"], correcting_source["id"],
                    original_source["contentHash"], correcting_source["contentHash"], changed):
        assert private not in repr((correction, history))


def test_declared_metadata_values_are_not_length_bounded_the_stated_residual(sdk):
    """⚠️ PINS THE STATED RESIDUAL, so it is a known bound rather than an
    implied one. The closed surface establishes that the node's property set is
    DECLARED; it does NOT bound the VALUES of the declared metadata fields. A
    caller that deliberately writes a body into ``title`` still stores it.

    Bounding short-metadata fields (what IS the maximum title?) is a VALUE
    policy and a product decision — this change does not take it. This test
    exists so the boundary is visible and so that ADDING such a policy is a
    deliberate, test-updating act.

    (1) It fails the day someone adds a length policy — which is the signal to
        update this test and the documentation that describes the residual.
    (2) REACHABLE: the body is routed through a declared key below.
    """
    s, _events = sdk
    body = "TITLE_SIZED_PAYLOAD " + ("raw. " * 300)
    s.register_source(RAW_URL, "conversation", contentHash="h1", title=body)
    assert _source_props(s)["title"] == body, (
        "a length policy now exists for a declared metadata field — update this "
        "test and the residual note in projection/entities.py"
    )


def test_rebuild_drops_a_payload_carried_by_an_entity_mutated_record(sdk):
    """Review round 4, P1: the ``EntityMutated`` fold arm is a WRITE PATH.
    ``_fold_entity_mutation``'s state-op branch replays the caller-supplied map
    with ``SET n += $s`` and consulted no allowlist, so a record emitted by the
    UNGUARDED ``_update_entity`` (round 3's hole) restored its payload on every
    rebuild — on any deployment that already ran an earlier head, the bytes are
    in the journal and no fix to the live writer retires them.

    (1) FAILS if the declaration gates only the live writers: the replayed
        ``EntityMutated`` carries the body straight onto the node.
    (2) REACHABLE: the record below is emitted through the real producer with
        the exact shape the unguarded ``_update_entity`` wrote.
    """
    s, events = sdk
    body = "ENTITY_MUTATION PAYLOAD " + ("raw transcript body. " * 120)
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    s._journal_entity_mutation(
        "Source", RAW_URL, "revise", state={"text": body, "format": "transcript"}
    )

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)

    props = _source_props(s)
    assert "text" not in props, sorted(props)
    assert body not in repr(props), "replay re-materialised the raw payload"
    assert set(props) <= ALLOWED_SOURCE_NODE_PROPS, (
        f"undeclared props survived replay: {sorted(set(props) - ALLOWED_SOURCE_NODE_PROPS)}"
    )
    # The DECLARED key in the same record still replays — the filter drops the
    # payload, it does not drop the mutation.
    assert props.get("format") == "transcript", sorted(props)


def test_rebuild_does_not_replay_a_state_change_from_an_entity_mutation(sdk):
    """Review round 5, P1: the fold's `:Source` arm filtered undeclared keys but still
    replayed the SERVER-MANAGED ones, so a journal line written by an earlier head — the
    ``rawState=None`` CLEAR that round 3's open guard journalled — resurrected a
    permanently deleted raw on every rebuild. A ``SourceCreated`` record owns the state;
    no legitimate ``EntityMutated`` producer exists for it, so replay must drop it.

    (1) FAILS if the fold drops only undeclared keys: the recorded clear is applied and
        the state reads back as ``present``.
    (2) REACHABLE: the record is emitted through the real journal producer with the
        exact shape the unguarded route wrote, and the read is checked.

    ⛔ RESTORED by the #10226 review (P1). The removal ledger said this went "with the
    methods it pin"; it pins none. ``create_source``, ``_journal_entity_mutation`` and
    ``rebuild_all`` all survive, and at the previous head NO test anywhere under
    ``tests/`` emitted ``state={"rawState": None}`` — so the ``rawState`` half of the
    ``EntityMutated`` replay rule was pinned NOWHERE, while the fold arm that must drop it
    stayed live (the surviving payload half, which this file keeps, does not cover it).
    """
    from tortoise.raw_state import RAW_DELETED

    s, events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1", raw_state=RAW_DELETED)
    assert _raw(s)["raw_state"] == RAW_DELETED
    s._journal_entity_mutation("Source", RAW_URL, "revise", state={"rawState": None})

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)

    assert _raw(s)["raw_state"] == RAW_DELETED, (
        "a replayed EntityMutated resurrected the raw the record says is gone"
    )
    assert _raw(s)["available"] is False


def test_the_generic_route_cannot_clear_or_forge_the_absent_state(sdk):
    """Review round 4, P1: the declaration HAS to admit ``rawState`` (or the state could
    not be written) — so an allowlist check alone let the tenant MCP route set it freely:
    ``rawState=None`` CLEARS a recorded absence (``SET n += {k: null}`` removes the key)
    and ``rawState='banana'`` persists an unvalidated value. Both silently resurrect a raw
    the record says is gone — the failure this issue exists to prevent — and the clear is
    journalled, so it survives a rebuild.

    (1) FAILS if the guard consults only ``_SOURCE_NODE_PROPS``: ``rawState`` is a member,
        so the clear and the forgery both go through.
    (2) REACHABLE: both spellings are passed through the real tenant surface, and the read
        is checked after each to prove the state actually moved.

    ⛔ RESTORED by the #10226 review (P1). Removed in `20e5613e67` on the premise that it
    went "with the methods it pin" — it pins NONE: every driver below
    (``create_source``, ``update_entity``) is a surviving approved method and the guard it
    exercises (``_SOURCE_SERVER_MANAGED_PROPS``) is still in the code. Removing it left
    the tenant CLEAR/FORGE path pinned nowhere in the tree while the behaviour it guards
    stayed live — exactly the state in which a regression re-opens the hole green.
    """
    from tortoise.raw_state import RAW_DELETED

    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1", raw_state=RAW_DELETED)
    assert _raw(s)["raw_state"] == RAW_DELETED

    # The CLEAR: without the server-managed guard this reads back as `present`.
    with pytest.raises(ValueError, match="server-managed"):
        s.update_knowledge(RAW_URL, rawState=None)
    assert _raw(s)["raw_state"] == RAW_DELETED, "the tenant route cleared the absence"

    # The FORGERY: an unvalidated value must not be persistable either.
    with pytest.raises(ValueError, match="server-managed"):
        s.update_knowledge(RAW_URL, rawState="banana")
    assert _raw(s)["raw_state"] == RAW_DELETED
    assert "banana" not in repr(_source_props(s))

    # The state is still reachable the sanctioned way — the refusal is not a
    # dead end, and `present` remains the documented way back.
    s.register_source(RAW_URL, "conversation", contentHash="h1", raw_state="present")
    assert _raw(s)["available"] is True


def test_the_declaration_covers_every_in_tree_source_writer(sdk):
    """Review round 4, P2: the declaration drifted from the node. It was written from the
    two writers I happened to be editing, but ``get_source_reliability`` also mints three
    keys — so the read filter silently DROPPED the reliability cache that the read had
    just returned to the caller. Naming keys one at a time does not scale; this asserts
    the invariant instead: every property an in-tree producer writes to a ``:Source`` is
    DECLARED.

    (1) FAILS the day a producer adds a key the declaration lacks — which is exactly the
        drift that produced the dropped-cache defect.
    (2) REACHABLE: each producer below is invoked for real and the node is read back, so
        the surface measured is the one that exists, not a literal.

    ⛔ RESTORED by the #10226 review (P2). Only the final assertion touched a deleted
    reader (``get_provenance_chain``); the producers-drift invariant above it drives four
    SURVIVING producers, and at the previous head two of them
    (``_materialize_session_source``, ``get_source_reliability``) appeared in this file
    only inside a comment — so the drift guard this test was written for no longer ran for
    half its population. The last assertion now reads through the surviving
    ``get_source_reliability`` (which serves the cached ``reliabilityComponents``); the
    filtered-read-BAG half is recorded as UNPINNED, because #4282 deleted the only reader
    that returned a ``:Source`` property bag.
    """
    from tortoise.projection.entities import _SOURCE_NODE_PROP_NAMES

    s, _events = sdk

    def _keys_at(prop: str, val: str) -> set:
        rows = s._get_proj().g.query(
            f"MATCH (n:Source {{{prop}: $v}}) RETURN properties(n)",
            params={"v": val},
        ).result_set
        return set(rows[0][0]) if rows else set()

    s.register_source(RAW_URL, "document", credibilityTier="T2", contentHash="h1",
                    title="t", source_path="/tmp/x.md")
    s._get_source_reliability(RAW_URL)          # the reliability cache writer
    produced = set(_source_props(s))

    # #5196 review round 2, P2: the docstring above says "each producer below is
    # invoked for real", but only two were — and the two the declaration's own
    # comment names as the reason several keys must be present (the DOCUMENT
    # writer and the session-capture writer) were never driven. A new undeclared
    # key on either could not fail here, which is the "derive the surface from
    # what I happened to edit" failure this test exists to replace.
    doc = s._create_document("cov-doc-5196", "note")
    doc_keys = _keys_at("url", doc["id"])     # `_upsert_document` MERGEs on url
    assert doc_keys, "the document writer produced no :Source"
    produced |= doc_keys

    s._materialize_session_source(
        "cov-5196", None, "2026-01-01T00:00:00+00:00")   # the session writer
    sess_keys = _keys_at("url", "session:cov-5196")
    assert sess_keys, "the session-capture writer produced no :Source"
    produced |= sess_keys

    # the index-merge writer (`_upsert_source`'s `run_clause`) — it minted
    # `__runId`, which this test could not see, so the declaration's own invariant
    # was unchecked for that producer (#5196 review round 3, P2).
    s.register_source(RAW_URL + "?merge", "document", contentHash="h1",
                    _merge_run_id="cov-rid-5196")
    merge_keys = _keys_at("url", RAW_URL + "?merge")
    assert merge_keys, "the index-merge writer produced no :Source"
    assert "__runId" in merge_keys, (
        "the writer no longer emits `__runId` — the declaration entry for it is "
        "now dead and this test would not notice")
    produced |= merge_keys

    assert produced, "the fixture produced no :Source — the assertion would be vacuous"
    undeclared = sorted(produced - set(_SOURCE_NODE_PROP_NAMES))
    assert not undeclared, (
        f"in-tree writers mint undeclared :Source properties {undeclared} — either "
        f"declare them in entities._SOURCE_NODE_PROPS or stop them at the writer; an "
        f"undeclared key is dropped from every filtered read"
    )
    # ...and the reliability cache the read just returned must not have been dropped.
    # (#4282: the original assertion read it back off `get_provenance_chain(...)[0]`
    # ["source"], the only reader that returned a `:Source` property bag. That reader is
    # deleted; this is the surviving half of the same property.)
    served = s._get_source_reliability(RAW_URL)
    assert served["cache"] in {"fresh", "recomputed"}, (
        f"the reliability cache did not round-trip: {served.get('cache')!r}")
    assert served.get("components"), (
        f"the reliability cache's components were dropped: {served!r}")






def test_a_url_only_source_stub_is_guarded_like_any_other_source(sdk):
    """#5196 review round 2, P1: the two `:Source` guards resolved with
    `MATCH (n:Source {id:$id})`, while the WRITE resolves a canonical label by its
    PRIMARY key then its SECONDARY — `("id", "url")` for `:Source` — falling
    through to `url` on an id miss. A url-only STUB was therefore WRITABLE while
    invisible to the guards. Measured before this fix:

        update_entity(<stub url>, text=<2 KB>)   → NOT refused, payload live
        update_entity(<stub url>, content=...)   → NOT refused, ruling B bypassed

    `test_the_declaration_covers_an_id_less_source_stub` pinned only the ALLOWED
    half (a declared key on a stub must not be refused), so this gap was
    unmeasured rather than absent.

    (1) FAILS if either refusal is missing: acceptance IS the payload landing.
    (2) REACHABLE: the source is minted by the real `link_source_to_entity`
        path and addressed by its `url` — the LOOKUP property — which is the
        addressing a caller (and a pre-#15735 journal) uses. ⛔ Its canonical
        `id` now EXISTS (`#15735`): the guard must cover the node whichever key
        reaches it, which is the property this test exists for.
    """
    s, _events = sdk
    body = "STUB_PAYLOAD " + ("z" * 2000)
    _memory(s)
    obj = s.create_entity("Object", "the doc's subject")["node"]["id"]
    s._link_source_to_entity(RAW_URL, obj, "Object")
    stubs = s._get_proj().g.query(
        "MATCH (n:Source {url:$u}) RETURN n.id", params={"u": RAW_URL}
    ).result_set
    assert stubs and stubs[0][0], "the fixture minted no :Source to address"

    with pytest.raises(ValueError, match="retired field"):
        s.update_knowledge(RAW_URL, content=body)
    with pytest.raises(ValueError, match="cannot be set on a :Source"):
        s.update_knowledge(RAW_URL, text=body)

    after = dict(s._get_proj().g.query(
        "MATCH (n:Source {url:$u}) RETURN properties(n)", params={"u": RAW_URL}
    ).result_set[0][0])
    assert "text" not in after and "content" not in after, sorted(after)
    assert body not in repr(after), "the stub route carried the payload"


def test_a_create_echo_does_not_return_props_the_call_never_wrote(sdk):
    """#5196 review round 2, P1: `_get_entity(_echo_written=...)` first returned
    the WHOLE node bag, so `create_source` on a MERGE-hit handed the caller a
    legacy payload that every filtered read withholds — measured, a 2400-byte
    `text` returned through the MCP tool `tortoise_create_source`.

    A create echo is a WRITE ACKNOWLEDGEMENT: it may return what THIS CALL wrote,
    never bytes the caller did not write and cannot read anywhere else.

    (1) FAILS if the create return carries `text`/`content`.
    (2) REACHABLE: the payload is planted with raw Cypher and asserted on the
        node first, so there is genuinely something to leak.
    """
    s, _events = sdk
    body = "LEGACY " + ("y" * 2400)
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) SET s.text=$b, s.content=$b",
        params={"u": RAW_URL, "b": body},
    )
    on_node = dict(s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN properties(s)", params={"u": RAW_URL}
    ).result_set[0][0])
    assert on_node.get("text") == body, "the fixture did not plant the payload"

    again = s.register_source(RAW_URL, "conversation", contentHash="h1")
    assert "text" not in again and "content" not in again, sorted(again)
    assert body not in repr(again), "the create echo handed back the legacy raw"


def test_a_create_echo_cannot_harvest_a_denied_key_from_the_node(sdk):
    """#5196 review round 3, P1: the echo re-added a key the caller merely NAMED
    and took the NODE's value for it, so ONE `create_source` naming the payload
    spellings returned every undeclared prop the node already held — measured,
    all seven, including a 2 KB body — on a call whose write DENIED them.

    (1) FAILS if any denied key comes back: the caller learns bytes it did not
        write and that no read path will serve it.
    (2) REACHABLE: the payload is planted with raw Cypher and asserted on the
        node first, and the call goes through the public `create_source`.
    """
    s, _events = sdk
    body = "LEGACY_BODY " + ("B" * 2000)
    planted = {"text": body, "snippet": body, "chunks": body, "blob": body}
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    sets = ", ".join(f"s.{k}=${k}" for k in planted)
    s._get_proj().g.query(
        f"MATCH (s:Source {{url:$u}}) SET {sets}",
        params={"u": RAW_URL, **planted},
    )
    on_node = dict(s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN properties(s)", params={"u": RAW_URL}
    ).result_set[0][0])
    assert on_node.get("text") == body, "the fixture did not plant the payload"

    # One call NAMING every planted key, with a placeholder value.
    again = s.register_source(
        RAW_URL, "conversation", contentHash="h1",
        **{k: "placeholder" for k in planted},
    )
    harvested = sorted(k for k in planted if k in again)
    assert not harvested, (
        f"the create echo harvested denied key(s) {harvested} from the node: "
        f"{ {k: str(again[k])[:24] for k in harvested} }"
    )
    assert body not in repr(again), "the create echo handed back the legacy body"

    # #5196 round 3, P3: the echo must not acknowledge a value the node does NOT
    # hold. Python folds the type away (`1 == True`), the graph does not.
    s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) SET s.flag = true", params={"u": RAW_URL})
    planted_flag = s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.flag", params={"u": RAW_URL}
    ).result_set[0][0]
    assert planted_flag is True, "the fixture did not plant the bool"
    same = s.register_source(RAW_URL, "conversation", contentHash="h1", flag=1)
    assert "flag" not in same, (
        f"a DENIED write was acknowledged with a value never stored: "
        f"{same.get('flag')!r} (the node holds the bool True)")

    # ...and the other direction: a TUPLE the write persisted reads back as a
    # LIST, and the echo must still acknowledge it — the key is undeclared, so
    # every read withholds it and the caller would have no path to it (#228).
    doc = s._create_document("echo-tuple-5196", "note", tags=("a", "b"))
    assert list(doc.get("tags") or []) == ["a", "b"], (
        f"a tuple persisted as an array was not echoed: {doc.get('tags')!r}")
    assert "tags" in doc, "the key itself was dropped from the echo"


def test_the_merge_run_token_is_not_caller_settable(sdk):
    """#5196 review round 3, P2: `__runId` had to be DECLARED (the writer puts it
    on the node), but declaring it in `_SOURCE_NODE_PROPS` ALSO made it writable,
    because that set doubles as `_update_entity`'s WRITE allowlist. Measured
    before this fix: `update_entity(url, __runId="TENANT_FORGED")` was accepted,
    journalled, and SURVIVED `rebuild_all`.

    (1) FAILS if the token is accepted, or if a forged value survives a rebuild.
    (2) REACHABLE: the refusal goes through the public route, and the contrast is
        asserted — a declared-but-unsettable key is refused as server-managed,
        while a DECLARED key is still updatable, so this cannot pass by the route
        refusing everything.
    """
    s, events = sdk
    s.register_source(RAW_URL, "document", contentHash="h1")
    with pytest.raises(ValueError, match="server-managed"):
        s.update_knowledge(RAW_URL, __runId="TENANT_FORGED")
    # The two routes the entity-update guard does NOT cover (#5196 round 4, P1):
    # the open DOCUMENT passthrough (#228), and the ingest bundle — `entities`
    # items are splatted into `create_document(**item)`.
    with pytest.raises(ValueError, match="server-managed"):
        s._create_document("doc-forge-5196", "note", __runId="DOC_FORGED")
    # The same guard on the document route covers the PARAMETER spelling too —
    # there it does not write `__runId`, but `_upsert_document` would persist it
    # as a literal undeclared node property (round 6, P2).
    with pytest.raises(ValueError, match="server-managed"):
        s._create_document("doc-forge-5196b", "note",
                          props={"_merge_run_id": "DOC_MID"})
    from tortoise.exceptions import BundleValidationError

    with pytest.raises(BundleValidationError) as exc:
        s._ingest({"entities": [{"type": "document",
                                "name": "bundle-forge-5196",
                                "documentKind": "note",
                                "__runId": "BUNDLE_FORGED"}]})
    assert any("__runId" in v["message"] for v in exc.value.violations), (
        exc.value.violations)
    # #5196 round 5: the PARAMETER spelling of the same token, through the props
    # route. Measured before this: `props={"_merge_run_id": ...}` wrote the
    # forged token onto the node.
    with pytest.raises(ValueError, match="server-managed"):
        s.register_source(RAW_URL + "?kw", "document", contentHash="h1",
                        props={"_merge_run_id": "KW_FORGED"})

    # ...and the NESTED spelling inside a bundle item must be a Phase-1 abort.
    # Before the flatten it reached Phase 2 and aborted AFTER an earlier section
    # had already committed, so the source below WOULD have persisted.
    with pytest.raises(BundleValidationError) as exc2:
        s._ingest({"sources": [{"url": RAW_URL + "?nested",
                               "sourceKind": "document"}],
                  "entities": [{"type": "document", "name": "ie-nested-5196",
                                "documentKind": "note",
                                "props": {"_merge_run_id": "PARTIAL_NESTED"}}]})
    assert any("_merge_run_id" in v["message"] for v in exc2.value.violations), (
        exc2.value.violations)
    committed = s._get_proj().g.query(
        "MATCH (n:Source {url:$u}) RETURN count(n)",
        params={"u": RAW_URL + "?nested"}).result_set[0][0]
    assert committed == 0, (
        "the bundle aborted in Phase 2 — an earlier section was already committed")

    forged = s._get_proj().g.query(
        "MATCH (n:Source) WHERE n.__runId IN ['DOC_FORGED','BUNDLE_FORGED'] "
        "RETURN count(n)").result_set[0][0]
    assert forged == 0, f"{forged} node(s) carry a forged merge-run token"
    s._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _source_props(s).get("__runId") != "TENANT_FORGED", (
        "a forged merge-run token survived the rebuild")
    # The contrast: the route still accepts a DECLARED property.
    s.update_knowledge(RAW_URL, format="transcript")
    assert _source_props(s)["format"] == "transcript"


def test_the_mcp_boundary_refuses_both_merge_token_spellings():
    """#5196 round 6, P2: the MCP `_SERVER_MANAGED_PROPS` entry is LOAD-BEARING
    and was untested. The MCP tools splat caller `props` into
    `create_source(**props)`, where `_merge_run_id` BINDS the parameter instead of
    landing in `**props` — so the SDK guard cannot see it and this boundary is the
    only guard on that route. Measured: removing the entry broke no test and let
    the call through.

    (1) FAILS if either spelling leaves the set, or if the boundary stops
        rejecting it.
    (2) REACHABLE: the assertion reads the real set and calls the real boundary.
    """
    from tortoise import mcp_server

    for key in ("__runId", "_merge_run_id"):
        assert key in mcp_server._SERVER_MANAGED_PROPS, (
            f"{key} left the MCP server-managed boundary — the splat route binds "
            f"the keyword and the SDK guard cannot see it")
        assert mcp_server._reject_server_managed_props({key: "X"}), (
            f"{key} was not rejected at the MCP boundary")


def test_a_same_state_recheck_does_not_move_the_stamp_live(sdk):
    """#5196 review round 3, P2: `rawStateAt` is ignored by
    `_source_payload_is_noop` (it is minted per call), but the ON MATCH clause
    still BUMPED it on every state-carrying write — so a same-state re-check
    mutated the live node while journalling nothing, and a rebuild reverted the
    stamp: live != replay, the divergence this lane exists to remove.

    (1) FAILS if the live stamp moves across the re-checks, or if the rebuilt
        stamp differs from the live one.
    (2) REACHABLE: the state is genuinely written first (its stamp asserted),
        and every re-check carries the SAME state.
    """
    s, events = sdk
    s.register_source(RAW_URL, "document", contentHash="h0")
    s.register_source(RAW_URL, "document", contentHash="h0", raw_state=RAW_DELETED)
    first = _source_props(s)["rawStateAt"]
    assert first, "the state write did not stamp rawStateAt"

    for _ in range(3):
        s.register_source(RAW_URL, "document", contentHash="h0",
                        raw_state=RAW_DELETED)
    live = _source_props(s)["rawStateAt"]
    assert live == first, "a same-state re-check moved the stamp on the live node"

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)
    replayed = _source_props(s)["rawStateAt"]
    assert replayed == live, (
        f"live {live!r} != replay {replayed!r} — the journal does not reproduce "
        f"the stamp the live node carries"
    )


def test_the_declaration_covers_an_id_less_source_stub(sdk):
    """Review round 4, P2: the guard resolved the node by ``n.url = $id OR
    n.id = $id`` but the write matches ``{label: {_ENTITY_ID_PROP[label]: $id}}``
    — ``:Source`` stubs minted by ``_link_source`` carry ``url`` and no ``id``. So
    a declared update to a stub was refused with a message naming a node the
    write could never have reached, while an undeclared one was refused for the
    right reason by accident. The guard must use the WRITE's predicate.

    (1) FAILS if the guard and the write use different predicates — the
        declared-key update raises ``ValueError`` here.
    (2) REACHABLE: the source is minted by the real ``link_source_to_entity``
        path and addressed by its ``url`` lookup, which is the addressing the
        guard must accept (its canonical ``id`` exists since ``#15735``, so the
        write resolves on the primary key while the CALLER names the url).
    """
    s, _events = sdk
    _memory(s)  # the Point whose raw the stub Source will belong to
    obj = s.create_entity("Object", "the doc's subject")["node"]["id"]
    s._link_source_to_entity(RAW_URL, obj, "Object")   # the real stub producer
    stubs = s._get_proj().g.query(
        "MATCH (n:Source {url:$u}) RETURN n.id", params={"u": RAW_URL}
    ).result_set
    assert stubs and stubs[0][0], "the fixture minted no :Source to address"
    # A declared key: must NOT be refused (previously it raised, describing a
    # node the write could not reach).
    s.update_knowledge(RAW_URL, format="transcript")




# NOTE (#3998): there is deliberately NO test here pinning the identity keys either
# way. #5438 (`58cd62ed3`, merged, and an ANCESTOR of this branch's base) made a
# url-keyed `:Source` WRITABLE through the generic entity surface, and main pins it
# in `tests/test_url_keyed_source_write_4649.py` — BOTH
# `::TestUrlKeyedSourceIsWritable::test_a_rekeying_update_returns_the_node_at_its_new_address`
# AND `::TestTheStateReadBackIsTheSameStatement::test_a_name_update_that_rekeys_a_url_source_still_journals`
# (two classes, not one). Restoring the refusal fails exactly those 2 tests —
# measured; that is 2 of the file's 30 collected tests at this head (an earlier
# revision of this note said "6", which is the union of the two named CLASSES, not
# the file; the count read 23 when this note was written and the file has grown
# since, so it is stated as a count-at-a-head rather than a standing fact). They are the pin; a second copy here could only
# disagree with them. An earlier revision of this file asserted the refusal, which
# is why this PR was red for its whole life.
#
# The residual a refusal was aimed at is NOT covered by those tests, so nothing
# here buys it back: a re-key rewriting the MERGE key, so a rebuild splits the
# `:Source` (two nodes) and a provenance-chain read over the Point returns EMPTY —
# measured live on the pre-#4282 head with a 1517-byte `url`. ⚠️ It cannot be
# re-measured from THIS tree: the chain read that produced that number was
# `get_provenance_chain`, one of the 26 public methods #4282 retired
# (`tortoise/sdk_retired.py`), and its Cypher + row shaping were inline in that
# method — no projection reader replaced it. What survives is the DATA, not the
# chain: the `:Source` / `extractedFrom` edges are still there, so the residual is
# still reachable by writing that two-hop query yourself. ⚠️ One CURRENCY-ONLY
# reader of the `references` hop does survive
# (`search_engine.read_reference_currency_links`), but it answers `currency`, not
# the chain — it is not a rebuilt provenance reader and does not make this number
# reproducible. The number is retained as the record of a measurement, not as a
# claim reproducible at this head. It is
# PRE-EXISTING to #3998 and it is #4649's structural issue (the outer label loop
# takes the FIRST matching label), recorded on #4649 — which is CLOSED, so it is
# neither open-tracked nor test-pinned. That is a real gap, stated rather than
# papered over: the structural fix belongs with #4649's loop, not with a guard on
# this write.




def test_index_entry_shape_carries_no_payload_field():
    """The entry is a REFERENCE by construction — there is no field a raw's
    bytes could be written into.

    (1) FAILS if the entry grows a payload-bearing key (``content``, ``body``,
        ``text``, ``raw``), which is how a reference turns back into a copy.
    (2) REACHABLE: the entry is built from a props dict that DOES contain the
        source's identity and version, so every legitimate key is present and
        the assertion is not vacuously true over an empty dict.
    """
    entry = raw_entry({"url": RAW_URL, "contentHash": "abc", RAW_STATE_PROP: RAW_DELETED})
    assert set(entry) == {
        "source_id", "content_hash", "raw_state", "raw_state_at",
        "available", "permanent", "retryable", "label", "message",
    }, sorted(entry)
    assert entry["source_id"] == RAW_URL and entry["content_hash"] == "abc"
    assert entry["available"] is False and entry["permanent"] is True


def test_absence_survives_a_rebuild(sdk):
    """The issue's own checklist: an absence recorded before a rebuild is still
    recorded after — the state rides the journal (``SourceCreated``) like every
    other source fact.

    (1) FAILS if the state is written only as a node property and never
        journalled: ``rebuild_all`` wipes the derived graph and replays, and
        the absence is lost.
    (2) REACHABLE: the journal is wired in the fixture and the absence is
        recorded BEFORE the rebuild.
    """
    s, events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    s.register_source(RAW_URL, "conversation", raw_state=RAW_DELETED)
    assert _source_props(s)[RAW_STATE_PROP] == RAW_DELETED
    expected_expiry = deletion_marker_expires_at(_source_props(s))
    assert expected_expiry is not None, "the live marker carries no expiry policy"

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)

    props = _source_props(s)
    assert props[RAW_STATE_PROP] == RAW_DELETED, "the absence did not survive rebuild"
    assert props["contentHash"] == "h1", "the version anchor did not survive rebuild"
    assert raw_availability(props).permanent is True
    # The marker carries its EXPIRY POLICY through the replay too: the policy is
    # derived from the RECORDED instant, so live and rebuilt agree byte for byte
    # (`derived = replay(journal)` covers the policy, not only the state).
    assert props[RAW_STATE_AT_PROP], "the marker lost its recorded instant"
    assert deletion_marker_expires_at(props) is not None
    assert deletion_marker_expires_at(props) == expected_expiry, (
        "the marker's expiry policy did not survive the rebuild"
    )


def test_an_observed_condition_leaves_nothing_for_a_rebuild_to_resurrect(sdk):
    """The ruling's structural half on the durability path: because a CONDITION
    is never stored, a rebuild has nothing to restore — and, critically, no
    path can mint one back onto the node.

    (1) FAILS if a condition reaches the journal: a rebuilt source would carry
        a ``rawState`` the ruling forbids, and the node's availability would
        change across a rebuild (``live != replay``).
    (2) REACHABLE: the journal is wired and a state-carrying write runs BEFORE
        the rebuild, so the fixture would catch a stored condition.
    """
    s, events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    for condition in RAW_OBSERVED_STATES:
        with pytest.raises(ValueError, match="observed live"):
            s.register_source(RAW_URL, "conversation", raw_state=condition)
    assert RAW_STATE_PROP not in _source_props(s), "a condition was stored live"

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)

    props = _source_props(s)
    assert RAW_STATE_PROP not in props, (
        "the rebuild materialised a stored condition the ruling forbids"
    )
    # The read still derives the condition from the live seam, and reports the
    # record (present) when nothing has been observed.
    assert resolve_raw_availability(props).state == RAW_PRESENT
    assert resolve_raw_availability(props, observed=RAW_OFFLINE).state == RAW_OFFLINE


def test_a_url_only_stub_that_collides_with_a_point_id_still_guards_the_write(sdk):
    """CORRECTED BY MEASUREMENT (#5196 review round 2, P1).

    This test previously asserted that a url-only `:Source` stub whose `url`
    equals a Point's id is UNREACHABLE by `update_entity`, and therefore that the
    guard must not widen to `url = $id`. **That premise is measurably false.**
    The write resolves each canonical label by its PRIMARY key then its SECONDARY
    (`("id", "url")` for `:Source`), and it does not stop after the first label
    that matches, so it writes to BOTH:

        update_entity(pid, format="transcript")
        → stub  keys: [..., 'format']     ← the :Source WAS written
        → point keys: [..., 'format']

    A guard that followed the old premise therefore left a url-only stub
    writable-but-unguarded: measured, `update_entity(<stub url>, text=<2 KB>)`
    persisted the payload live and into the journal.

    (1) FAILS if the guard ignores the reachable colliding stub: a retired field
        is accepted and lands on a `:Source`, violating ruling B.
    (2) REACHABLE: the stub is minted by the public `extractedFrom` link and the
        update goes through the public `update_entity`.

    KNOWN CONSEQUENCE, deliberate and narrow: because the write reaches the
    colliding `:Source` too, a D10-retired field is refused even though the
    caller's `id` names the Point. The alternative is letting `content` land on a
    `:Source`. The shape needs a Point id to equal a `:Source` url — nonsense
    data (a Point id is not a URL), which is why this is bounded. The structural
    fix is to stop the label loop at the first match so one id cannot mutate two
    nodes; that belongs to #4649's OR-SET write, not here.
    """
    s, _events = sdk
    pid = s._create_point("statement", "point A content")["id"]
    # A url-only `:Source` STUB keyed by the Point's id — the shape
    # `_link_source`/`_mint_source_stub` create (a `url`, no `id`).
    s._create_point("statement", "sibling", extractedFrom=pid)
    stub = s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.id", params={"u": pid}
    ).result_set
    assert stub, "no url-only stub was minted — the setup is unreachable"
    assert stub[0][0] != pid, (
        "the stub carries `id` == the Point's id, so it does not exercise the "
        "url-only shape this test exists to pin")
    # A DECLARED field is still writable, and this asserts the measurement the
    # correction above rests on — that the write reaches the colliding stub.
    s.update_knowledge(pid, format="transcript")
    assert s._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.format", params={"u": pid}
    ).result_set[0][0] == "transcript", (
        "the write no longer reaches the colliding stub — the guard's premise "
        "would then need re-deriving from this measurement")
    assert s._get_point(pid)["format"] == "transcript"
    # A D10-retired field IS refused, because the write would put it on the
    # `:Source` above — ruling B applies to every `:Source` the write reaches.
    with pytest.raises(ValueError, match="retired field"):
        s.update_knowledge(pid, content="edited point A content")

def test_provenance_reads_do_not_raise_and_invent_no_raw_for_a_sourceless_point(sdk):
    """Criterion (2), on the SURVIVING read door: `provenance()` returns a VALUE.

    ⛔ This is the surviving half of `test_reads_do_not_raise_when_the_raw_is_
    unreachable`, which #4282 deleted with `get_provenance_chain` — that method is
    one of the 26 retired doors (`tortoise/sdk_retired.py`), so the two assertions
    that read through it are gone WITH their driver and are not restored here.
    What IS restored is the half that reads through a method that SURVIVES, and it
    is restored because nothing else at this head covers it: no test asserted that
    a point with NO source at all gets no `raw` block invented for it, and an
    invented block would fabricate a raw-availability state out of nothing.

    (1) FAILS if `provenance()` raises for an absent raw, returns an `error`
        payload instead of the state, or hands a sourceless point a `raw` key.
    (2) REACHABLE: the deletion is recorded and read below; the three observed
        conditions are read over the real source row; the sourceless point is
        created by `create_point` with no `extractedFrom` and no session context.
    """
    s, _events = sdk
    s.register_source(RAW_URL, "conversation", contentHash="h1")
    pid = _memory(s)
    # Taken over a record with no marker (a recorded act wins), so the live reads
    # below observe the plain row rather than the deletion just written.
    plain = _source_props(s)

    s.register_source(RAW_URL, "conversation", raw_state=RAW_DELETED)
    prov = _chain(s, pid)                        # must not raise
    assert prov["raw"]["raw_state"] == RAW_DELETED
    assert "error" not in prov

    for cause in RAW_OBSERVED_STATES:
        entry = raw_entry(plain, observed=cause)
        assert isinstance(entry, dict) and entry, "the live read went silent"
        assert entry["raw_state"] == cause
        assert entry["available"] is False and entry["label"] and entry["message"]
    # A hostile observation is a value too, not an exception.
    assert raw_entry(plain, observed=object())["raw_state"] == RAW_UNRECOGNISED

    # A point with NO source at all: still no raise, and NO raw key invented.
    orphan = s._create_point("statement", "orphan claim")["id"]
    assert "raw" not in s._check_confidence(orphan, include_provenance=True,
        require_calibration=False)['provenance']
