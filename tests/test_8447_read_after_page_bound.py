"""#8447 row #6 — an out-of-domain page ask is REFUSED, never silently clamped.

The defect, measured at ``7df48ec7c`` (``tortoise/event_store.py:895``)::

    limit = max(1, min(int(limit), 1000))

With 1001 events in the store, ``read_after(proj, 0, limit=5000)`` returned
1000 rows and said nothing, and ``sdk.poll_events(limit=5000)`` returned
``{'events': [...1000 rows...], 'next_cursor': ...}``. A client that asked for
5000 and got 1000 reads ``len(events) < limit`` as *the stream is drained* —
1 event withheld in this reproduction, 4000 in the general case, with no field
anywhere saying so. That is exactly the contract #8447 pins: a bounded
operation returns complete results or says it is incomplete; it never returns a
silently truncated page that is indistinguishable from a complete one.

The bound itself is not new, and it is not invented here — it was declared in
two places and silently clamped in two others:

* declared: ``GET /v1/events`` — ``Query(100, ge=1, le=MAX_PAGE)`` (already
  REFUSES 422) — and ``read_after``'s own docstring ("default 100, max 1000");
* clamped: this seam (the defect) and ``webhook_delivery``'s caller, which
  carried its own ``min(..., 1000)`` — now derived from ``MAX_PAGE`` like the
  REST route (one instrument, #1178), with its ``more_pending`` comparison
  moved onto that same clamped page instead of the unclamped batch.

These tests pin both directions: an out-of-domain ask refuses (so no path can
clamp it silently), and an in-domain ask still returns its rows (so the refusal
is not over-broad). Three tests are the no-false-refusal guards — they pass
under the clamp-restore mutation (``MAX_PAGE`` left in place), which is a
narrower claim than "they pass on the pre-fix tree": two of them name
``MAX_PAGE``, which does not exist at ``7df48ec7c``, so against that tree they
ERROR.
"""
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tortoise import event_store


def test_the_rest_route_declares_the_seam_s_bound():
    """#1178: the route's declared maximum IS the seam's, not a second literal.

    A drift here is not cosmetic — a route that accepts a larger ``limit`` than
    ``read_after`` refuses hands the seam an out-of-domain page and answers 400
    to a request its own validator called legal.

    The two DEFAULTS are pinned here for the same reason, and they are the half
    a ``(minimum, maximum)`` assertion is blind to: neither default is derived
    from ``MAX_PAGE`` (the route's ``Query(100, ...)`` and the seam's
    ``limit=100`` are both literals), so lowering ``MAX_PAGE`` below 100 leaves
    every caller that passes NO limit out of domain — the route would advertise
    a default the seam refuses, and ``read_after(proj, 0)`` would raise — while
    the maximum still matched. Two independent literals must stay ``<=`` the
    bound, so the relation is asserted, not just the endpoints.
    """
    import inspect

    from tortoise.hosted_api import app
    from tortoise.sdk import TortoiseSDK

    params = app.openapi()["paths"]["/v1/events"]["get"]["parameters"]
    limit = next(p for p in params if p["name"] == "limit")
    schema = limit["schema"]
    assert (schema.get("minimum"), schema.get("maximum")) == (
        1, event_store.MAX_PAGE), schema

    # The route's OWN advertised default, and the two defaults a caller who
    # passes no `limit` actually lands on.
    assert schema["minimum"] <= schema["default"] <= schema["maximum"], schema
    for label, fn in (("event_store.read_after", event_store.read_after),
                      ("TortoiseSDK.poll_events", TortoiseSDK.poll_events)):
        default = inspect.signature(fn).parameters["limit"].default
        assert 1 <= default <= event_store.MAX_PAGE, (
            f"{label}'s default {default} is outside 1..{event_store.MAX_PAGE}"
            " — a caller that passes no limit would be REFUSED")


def _seed(proj, n: int) -> None:
    """Create `n` :GraphEvent rows in one query.

    Direct Cypher rather than `n` × `append_event` calls: this file is about
    the READ seam's parameter domain, and the dedup test in
    `tests/test_event_store.py` seeds the same way. `read_after` needs no
    index (its `seq` ordering comes from ORDER BY, not the range index).

    ``ts`` is stamped LIVE, not fixed: `poll_events` lazily runs
    `purge_expired(30d)` once per process, and a fixed 2026-01-01 stamp makes
    every seeded row retention bait — the at-cap poll test then returns `[]`
    whenever it happens to be the first poll in the process (measured).
    """
    proj.g.query(
        "UNWIND range(1, $n) AS i CREATE (:GraphEvent {seq: i, "
        "event_id: 'e' + toString(i), type: 'PointAdded', "
        "ts: $ts, payload: '{}'})",
        params={"n": int(n),
                "ts": datetime.now(UTC).isoformat()},
    )


def test_over_limit_ask_refuses_rather_than_clamping(sdk_factory, tmp_path):
    """5000 asked, 1001 available → REFUSED.

    Pre-fix this returned 1000 rows (a page the caller cannot tell from "the
    stream ends at 1000"): the assertion below is that the ask fails instead.
    """
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, event_store.MAX_PAGE + 1)
    assert len(event_store.read_after(proj, 0, limit=event_store.MAX_PAGE)) == \
        event_store.MAX_PAGE, "the store holds more than one full page"

    with pytest.raises(ValueError) as exc:
        event_store.read_after(proj, 0, limit=5000)
    msg = str(exc.value)
    assert "1000" in msg and "5000" in msg, msg
    assert "clamped" in msg, msg


def test_a_fractional_ask_refuses_instead_of_being_floored(sdk_factory, tmp_path):
    """`limit=2.9` used to serve 2 rows — the caller's ask, silently shrunk.

    `int(limit)` flooring is the same defect in miniature: the page is shorter
    than the ask for a reason nothing reports, and the refusal message would
    name a value the caller never passed (`5000.7` → "got 5000").
    """
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, 5)
    for bad in (2.9, "5000"):
        with pytest.raises(ValueError) as exc:
            event_store.read_after(proj, 0, limit=bad)
        assert "whole number" in str(exc.value), str(exc.value)
    # values int() also floors but `isinstance(x, float)` does NOT catch
    from decimal import Decimal

    with pytest.raises(ValueError) as exc:
        event_store.read_after(proj, 0, limit=Decimal("2.9"))
    assert "2.9" in str(exc.value), str(exc.value)
    # and `inf` is the seam's refusal, not an OverflowError a ValueError
    # caller would miss
    with pytest.raises(ValueError):
        event_store.read_after(proj, 0, limit=float("inf"))
    # an integral float is NOT refused (no false refusal)
    assert len(event_store.read_after(proj, 0, limit=3.0)) == 3


def test_a_duplicate_event_id_inside_a_full_page_shrinks_it(sdk_factory, tmp_path):
    """A short page is STILL not proof the stream is drained — pinned, not fixed.

    Dedup runs AFTER the query's ``LIMIT``: 5 rows with a duplicate at position
    3 return 3 distinct rows for ``limit=4``, while ``seq=5`` exists and was
    never delivered. This is pre-existing and structurally separate from
    #8447's clamp (the state is normally prevented by the unique constraint),
    so it is documented in `read_after`'s docstring and pinned here rather than
    left as "the clamp was the only way to get a short page".
    """
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, 5)
    # make seq=3 a DUPLICATE of seq=2's event_id — the state the dedup defends
    # against (tests/test_event_store.py::test_read_dedups_duplicate_event_ids
    # builds the same one)
    proj.g.query("MATCH (e:GraphEvent {seq: 3}) SET e.event_id = 'e2'")

    page = event_store.read_after(proj, 0, limit=4)
    assert [e["seq"] for e in page] == [1, 2, 4]
    assert len(page) < 4, "a short page — the very shape that reads as drained"
    tail = event_store.read_after(proj, page[-1]["seq"], limit=4)
    assert [e["seq"] for e in tail] == [5], "...and rows beyond it DID exist"


def test_a_bool_ask_is_not_a_page_size(sdk_factory, tmp_path):
    """`limit=True` / `False` are REFUSED, not read as 1 / 0.

    ``bool`` is an ``int`` subclass, so the value comparison alone
    (``int(raw) != raw``) lets both through: ``int(True) == True`` serves a
    1-row page for an ask that is not a number, and ``int(False) == False``
    falls to the RANGE message — "got 0" — which names a value the caller
    never passed. ``webhook_delivery._as_seq`` states the same rule.
    """
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, 3)
    for bad in (True, False):
        with pytest.raises(ValueError) as exc:
            event_store.read_after(proj, 0, limit=bad)
        assert "whole number" in str(exc.value), (bad, str(exc.value))


def test_domain_low_end_refuses(sdk_factory, tmp_path):
    """`limit=0` / negative are out of domain too.

    Pre-fix `max(1, ...)` silently served 1 row for an ask of 0 — the same
    silent rewrite of the caller's ask, in the other direction. The other
    bounded tool in this repo already refuses it (`limit must be >= 1`).
    """
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, 3)
    for bad in (0, -1):
        with pytest.raises(ValueError) as exc:
            event_store.read_after(proj, 0, limit=bad)
        assert "between 1 and 1000" in str(exc.value), str(exc.value)


def test_at_the_cap_is_legal_and_returns_a_full_page(sdk_factory, tmp_path):
    """`limit=MAX_PAGE` is IN contract — it must not be refused.

    Exactly-at-limit is the boundary the refusal must not swallow: the caller
    asked for one page of the size it is allowed to ask for, and the page is
    honest because the cursor continues.
    """
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, event_store.MAX_PAGE + 1)

    page = event_store.read_after(proj, 0, limit=event_store.MAX_PAGE)
    assert len(page) == event_store.MAX_PAGE
    assert page[-1]["seq"] == event_store.MAX_PAGE


def test_in_contract_ask_returns_its_rows(sdk_factory, tmp_path):
    """The ordinary short page is untouched (no over-broad refusal)."""
    sdk = sdk_factory(tmp_path)
    proj = sdk._get_proj()
    _seed(proj, 3)

    page = event_store.read_after(proj, 0, limit=100)
    assert [e["seq"] for e in page] == [1, 2, 3]


def test_poll_events_refuses_the_same_ask(sdk_factory, tmp_path):
    """The SDK's one pass-through `limit` inherits the refusal.

    `poll_events` hands the caller's `limit` straight to `read_after`
    (`sdk.py`), so this is the path a user reaches from Python and from
    `tortoise_events_poll`. Pre-fix it answered `{'events': [...1000...],
    'next_cursor': ...}` — a shortened page with no marker, and
    `len(events) < limit` reading as "drained".
    """
    sdk = sdk_factory(tmp_path)
    _seed(sdk._get_proj(), event_store.MAX_PAGE + 1)

    with pytest.raises(ValueError) as exc:
        sdk.poll_events(limit=5000)
    assert "between 1 and 1000" in str(exc.value), str(exc.value)


def test_poll_events_at_the_cap_still_answers(sdk_factory, tmp_path):
    """`poll_events(limit=1000)` keeps paging exactly as before."""
    sdk = sdk_factory(tmp_path)
    _seed(sdk._get_proj(), event_store.MAX_PAGE + 1)

    reply = sdk.poll_events(limit=event_store.MAX_PAGE)
    assert len(reply["events"]) == event_store.MAX_PAGE
    assert reply["next_cursor"]  # a page of the allowed size, continued by cursor


def test_the_contract_change_and_its_departure_are_stated_where_they_are_read():
    """The domain is disclosed on the public method, and the departure is marked.

    This PR changes what ``poll_events(limit=5000)`` DOES — it raises where it
    used to answer a 1000-row page — so the domain belongs in the docstring a
    caller reads, not only in the message they get after the fact.
    ``tortoise/sdk.py`` is otherwise not in this diff: the sentence is a
    NET-ZERO-LINE edit inside the existing "Types are validated …" line,
    because ADDING lines there moves ``_extract_session_v2`` and its call site,
    which reddened the FROZEN citation pins in ``tests/test_7949_capstone_*`` until
    `#15731` DELETED them; nothing re-grades those cites now (that is what ``c437c2c6d`` was for).

    The second half pins the ``OVERRIDES:`` marker. The seam makes TWO
    departures from AIP-158, and both are named there: coerce-down for an
    over-max page size is AIP-158's (Google-approved) default, and AIP-158
    answers a ``page_size`` of 0 with the API's DEFAULT rather than an error.
    An unmarked departure is invisible to the lane holding the AIP, which is
    how "restore the default-sized page" reads as a bug fix and re-opens
    #8447's silent truncation.

    Both halves fail on the pre-fix tree: neither the sentence nor the marker
    existed, and the two-departure assertions fail on the marker this PR first
    shipped (which named only the over-max one).
    """
    from tortoise.sdk import TortoiseSDK

    doc = TortoiseSDK.poll_events.__doc__ or ""
    assert "1..MAX_PAGE" in doc, (
        "poll_events' docstring must name the limit domain — it is the public "
        "method whose behaviour this PR changes (#8447 row #6)")

    src = Path(event_store.__file__).read_text(encoding="utf-8")
    lines = src.splitlines()
    marker = [ln for ln in lines if ln.lstrip("#: ").startswith("OVERRIDES:")]
    assert len(marker) == 1, f"expected one OVERRIDES line, found {marker}"

    # BOTH departures, not just the over-max one: the code also refuses
    # `page_size = 0`, which AIP-158 answers with the DEFAULT ("The API must
    # not return an error"). Unmentioned, a lane holding that AIP restores a
    # default-sized page believing it is undoing a bug. Read over the whole
    # marker block, since the two departures are numbered continuation lines.
    start = lines.index(marker[0])
    block = "\n".join(lines[start:start + 22])
    assert "AIP-158" in block and "coerce-down" in block, block
    assert "page_size` of 0 is refused" in block, block
    assert "must not return an error" in block, block
    # ...and the token point is stated as THIS seam's reason, not as AIP-158's
    # condition (`the AIP does not qualify its coerce-down that way`).
    assert "does not qualify" in block, block
