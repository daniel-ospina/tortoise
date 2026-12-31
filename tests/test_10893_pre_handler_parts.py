"""#10893 (second cycle) — a six-second ``pre_handler`` must name its mechanism.

The first cycle merged ``#14032``, which removed *probe start* work from the
request's accounting, and the criterion still failed: measured after the deploy,
``GET /v1/search`` reported ``pre_handler 5996.5 · embed_encode 4003.0 ·
retrieval 1199.0`` — the request waited **six seconds before its handler ran**.

``pre_handler`` is one number and three different mechanisms produce exactly it:

* the event loop was saturated by another request's synchronous work (the
  ``#2988``/``#3498`` class) — fix: get that work off the loop;
* the credential/org dependency stack was slow — fix: the dependency;
* the handler was waiting for a read-lane worker (``#13528``) — fix: the lane.

Fixing the wrong one is what the first cycle did, so the attribution has to be a
measurement. ``read_stages.PRE_HANDLER_PARTS`` is that measurement: the same
cursor that accumulates ``pre_handler`` also accumulates named intervals, so the
parts sum to the total by construction — no reconciliation, no second clock.

What this file pins, in order of what would break silently:

1. THE SUM — parts and total are one accumulation. A drift here would publish a
   decomposition that does not add up, i.e. an attribution an operator would read
   as fact while it silently loses seconds;
2. THE DIRECTION — ``note(p)`` closes the interval that ENDED, so a call site
   that notes *before* the work attributes it to the wrong part (and the wrong
   fix follows);
3. THE READ-LANE GUARD — the remainder is only ever called ``read_lane`` when the
   last note was the read hand-off. Anything else is ``other``, because naming an
   unmeasured interval after a mechanism is the inference this change removes;
4. ADDITIVE-ONLY — the wire body is untouched, the closed vocabularies still
   refuse unknown names, and an unbound process pays one ContextVar read;
5. THE WIRING — the four boundaries are actually noted in ``hosted_api``. A
   decomposition nobody feeds is a confident zero.
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import threading
import time
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import pytest

from tortoise import read_stages as rs
from tortoise.read_stages import (
    PRE_HANDLER_PART_SET,
    PRE_HANDLER_PARTS,
    STAGE_CAPTURE_GATES,
    STAGE_EMBED_ENCODE,
    STAGE_EMBED_GET,
    begin,
    note,
    request_stages,
    stage_view,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOSTED = _REPO_ROOT / "tortoise" / "hosted_api.py"


# ── 1. the sum ──────────────────────────────────────────────────────────────

def test_the_parts_sum_to_pre_handler_exactly(monkeypatch):
    """One accumulation, two views — never two clocks reconciled later.

    ⛔ THE ORIGINS ARE DELIBERATELY NON-DEGENERATE: the transport ARRIVAL
    (``started_at``) is 10 s BEFORE the clock this request is constructed at.
    In production ``begin(started_at=t0)`` is called with the arrival while the
    object is built later (the transport seam's ``request_stages =
    _begin_read_stages(t0)`` in ``hosted_api.py``), so the interval the
    ``middleware`` part is defined as — *arrival → the handler task created* —
    is exactly that gap. Making the two origins the same instant (as this row
    used to) leaves the sum invariant true under the mutant the invariant
    exists to prevent: ``self._parts_t0 = now`` — the mutant replaces
    ``self._parts_t0 = self._started_at`` in ``ReadStages.__init__``.

    ⛔ A ``file:line`` cite in a docstring is the pointer a fixer follows to re-run
    the mutant, and this one had already gone stale: it read ``:335`` until the
    ``_NOT_MARKABLE`` block above it inserted exactly 24 lines (#14086 round-3
    review, R3-2). Re-measured at this head rather than adjusted by arithmetic.
    """
    clock = {"t": 1000.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    stages = begin(started_at=990.0)
    for part, advance in (("middleware", 0.010), ("dispatch", 0.250),
                          ("sdk_open", 0.500), ("read_submit", 0.002),
                          ("read_lane", 1.250)):
        clock["t"] += advance
        stages.note(part)
    clock["t"] += 0.0
    stages.mark(STAGE_EMBED_GET)

    spent = stages.spent_ms()
    parts = stages.parts_ms()
    assert set(parts) == {"middleware", "dispatch", "sdk_open", "read_submit",
                          "read_lane"}
    # The arrival → construction interval is the FIRST part's whole content, so
    # a parts cursor started anywhere but at the arrival loses that 10 s. The
    # part is published in MILLISECONDS (`_close_part_unlocked` scales seconds
    # by 1000), so a 10 s gap is 10 000 ms and the middleware note adds 10.0 ms.
    # This is the row that kills `self._parts_t0 = now`.
    assert parts["middleware"] == pytest.approx(10_000.0 + 10.0, abs=0.2)
    assert sum(parts.values()) == pytest.approx(spent["pre_handler"], abs=0.2)


def test_the_DERIVED_stage_cannot_be_marked(monkeypatch):
    """``pre_handler`` is derived, never marked — the sum survives someone typing it.

    ⛔ THE INVARIANT WAS BREAKABLE THROUGH THE PUBLIC VOCABULARY (#14086 review
    F5). ``pre_handler`` IS in ``STAGES`` — readers group on it and both
    ``spent()`` and the breach row publish it — so ``mark()``'s closed-vocabulary
    guard ACCEPTED the name. A first ``mark("pre_handler")`` arms and banks the
    interval correctly, but it then leaves ``_stage == "pre_handler"``, so the
    NEXT mark takes ``mark()``'s ``else`` branch and adds a SECOND interval to
    ``_spent["pre_handler"]`` that no part covers: ``sum(parts) <
    pre_handler`` while ``snapshot()`` publishes both as if they reconciled.
    That is precisely the drift this file's item 1 exists to prevent, reached
    without touching the accumulation.

    Nothing called it (measured: no ``mark("pre_handler")`` call site in the
    tree), which is why the row drives the mark ITSELF instead of waiting for a
    caller: the claim is "by construction", and a construction that depends on
    nobody typing a name is not one.

    Non-vacuity: deleting the ``STAGE_PRE_HANDLER`` refusal in ``mark()`` reds
    this row and only this row — ``sum(parts)`` then reads 10250 against a
    ``pre_handler`` of 10750.
    """
    clock = {"t": 1000.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    stages = begin(started_at=990.0)
    clock["t"] += 0.25
    stages.note("dispatch")
    # The shape the vocabulary accepts and the decomposition cannot survive.
    stages.mark(rs.STAGE_PRE_HANDLER)
    clock["t"] += 0.5
    stages.mark(STAGE_EMBED_GET)

    spent = stages.spent_ms()
    parts = stages.parts_ms()
    assert parts, "the read start must still publish a decomposition"
    assert sum(parts.values()) == pytest.approx(spent["pre_handler"], abs=0.2), (
        "marking the DERIVED stage opened a second `pre_handler` interval that "
        "no part covers — the parts no longer sum to the total")


def test_the_UNMARKED_state_cannot_be_marked(monkeypatch):
    """``unmarked`` means "no read stage was recorded" — a mark must not fake it.

    ⛔ THE MIRROR OF THE ROW ABOVE (#14086 round-2 review, F4). ``unmarked`` is
    also in ``STAGES``, and its own docstring defines it as *"no read stage was
    recorded before the bound expired"* — a state ``snapshot()`` publishes and a
    reader draws a conclusion from. On an ARMED timeline a ``mark("unmarked")``
    passes the closed-vocabulary guard, takes the ``else`` branch, closes the
    open stage and leaves ``_stage == "unmarked"`` — so a breached caller's body
    reports "no read stage was recorded" for a request whose stages WERE
    measured. That is the unsupported-inference shape this whole change exists to
    remove (#10893), reachable by a typo.

    Non-vacuity: dropping ``STAGE_UNMARKED`` from ``_NOT_MARKABLE`` reds this row
    and only it — ``current()`` then reads ``unmarked`` where ``embed_get`` was
    the stage actually entered.
    """
    clock = {"t": 1000.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    stages = begin(started_at=1000.0)
    clock["t"] += 0.01
    stages.mark(STAGE_EMBED_GET)
    clock["t"] += 0.01
    stages.mark(rs.STAGE_UNMARKED)

    assert stages.current() == STAGE_EMBED_GET, (
        "`unmarked` is not a stage a read path enters — marking it reported "
        "'no read stage was recorded' for a request that measured one")
    # The harm surface is the PUBLISHED view, not just the accessor: `stages_ms`
    # carries closed stages only (`embed_get` is still open), while `stage` is
    # what a breach row hands an operator as the cause.
    assert stages.snapshot()["stage"] == STAGE_EMBED_GET


def test_a_request_with_no_notes_still_decomposes():
    """The remainder is published, under its own honest name."""
    stages = begin()
    stages.mark(STAGE_EMBED_GET)
    parts = stages.parts_ms()
    assert list(parts) == ["other"]
    assert sum(parts.values()) == pytest.approx(
        stages.spent_ms()["pre_handler"], abs=0.2)


# ── 2. the direction ────────────────────────────────────────────────────────

def test_a_note_closes_the_interval_that_ended(monkeypatch):
    """``note("sdk_open")`` says "up to now was the SDK open" — not "starts now"."""
    clock = {"t": 500.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    stages = begin(started_at=500.0)
    clock["t"] += 2.0                      # the SDK open itself
    stages.note("sdk_open")
    clock["t"] += 0.001                    # trivial handler work
    stages.note("read_submit")
    stages.mark(STAGE_EMBED_GET)

    parts = stages.parts_ms()
    assert parts["sdk_open"] == pytest.approx(2000.0, abs=1.0)
    assert parts["read_submit"] == pytest.approx(1.0, abs=1.0)


# ── 3. the read-lane guard ──────────────────────────────────────────────────

def test_the_remainder_is_read_lane_only_after_the_hand_off(monkeypatch):
    """Two runs, one difference: whether the read hand-off was noted."""
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    with_hand_off = begin(started_at=0.0)
    with_hand_off.note("read_submit")
    clock["t"] += 1.0
    with_hand_off.mark(STAGE_EMBED_GET)
    assert set(with_hand_off.parts_ms()) == {"read_lane"}

    # ⛔ THE REMAINDER INTERVAL MUST BE NON-ZERO, or this row is inert: the
    # mutant it names (`"read_lane" if _last_part == "read_submit" else
    # "other"` → `"read_lane"`) banks `read_lane = 0.0` on a zero-length
    # interval and `parts_ms()`'s `ms > 0.0` filter hides it — the assertion
    # then reads identically with the guard present and deleted (#14086 F3).
    without = begin(started_at=0.0)
    without.note("sdk_open")
    clock["t"] += 1.0
    without.mark(STAGE_EMBED_GET)
    parts = without.parts_ms()
    assert set(parts) == {"sdk_open", "other"}, (
        "a route that never handed work to the read lane must not have its "
        "pre-handler time published as a read-lane wait")
    assert parts["other"] == pytest.approx(1000.0, abs=1.0)


# ── 4. additive-only ────────────────────────────────────────────────────────

def test_an_unknown_part_is_refused_rather_than_published(monkeypatch):
    """The closed vocabulary is load-bearing: one unknown key voids the PROP.

    ⛔ THE CLOCK ADVANCES BEFORE THE GUARDED NOTE, or this row is inert
    (#14086 F2): with the note landing at a zero-length interval, the guard
    present and the guard deleted publish the identical `{"other": …}` (the
    unknown part is filtered by `ms > 0.0`), so no mutant reds here. The
    downstream cost of a leaked name is not cosmetic — the emit site
    (`hosted_api._emit_wait_bound_breach`) drops the WHOLE
    `read_pre_handler_parts` prop when one key is outside the vocabulary, so
    one typo would silently void the entire decomposition.
    """
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    clock["t"] += 0.5
    stages.note("not_a_part")      # would bank 500.0 ms IF it were published
    clock["t"] += 0.5
    stages.mark(STAGE_EMBED_GET)
    parts = stages.parts_ms()
    assert "not_a_part" not in parts, (
        "an unknown part name published — the emit site would then drop the "
        "whole decomposition for this request")
    assert parts == {"other": 1000.0}, (
        "the refused note must not move the parts cursor: the whole interval "
        "belongs to the remainder")


def test_the_part_vocabulary_is_a_closed_set_of_named_parts():
    assert PRE_HANDLER_PARTS
    assert frozenset(PRE_HANDLER_PARTS) == PRE_HANDLER_PART_SET
    assert len(PRE_HANDLER_PART_SET) == len(PRE_HANDLER_PARTS)
    # Disjoint from the STAGE vocabulary: a part is a slice of `pre_handler`,
    # and publishing one under a stage name would make the two tables
    # indistinguishable to a dashboard grouping either of them.
    assert not (set(PRE_HANDLER_PARTS) & set(rs.STAGES))


def test_a_note_after_the_read_started_is_ignored(monkeypatch):
    """`pre_handler` is CLOSED at the first mark; a late note must not reopen it."""
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    clock["t"] += 0.1
    stages.note("dispatch")
    clock["t"] += 0.1
    stages.mark(STAGE_EMBED_GET)
    before = stages.parts_ms()
    clock["t"] += 5.0
    stages.note("read_lane")
    assert stages.parts_ms() == before
    assert "read_lane" not in before


def test_the_wire_view_still_withholds_the_decomposition(monkeypatch):
    """A caller cannot act on "time went by before my handler ran"."""
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    clock["t"] += 0.2
    stages.note("dispatch")
    stages.mark(STAGE_EMBED_GET)
    assert stages.parts_ms(), "the decomposition exists…"
    assert "pre_handler_parts" not in stages.wire_snapshot(), (
        "…and must never reach the refusal BODY")


def test_the_snapshot_carries_the_decomposition_to_its_publication_site(monkeypatch):
    """⛔ The ONE line that DELIVERS this change: `snapshot()`'s carrier.

    Every other row here calls `parts_ms()` directly, the wire row asserts the
    key's ABSENCE and the log row is fed a hand-built view — so deleting
    `view["pre_handler_parts"] = parts` would publish the decomposition
    NOWHERE (no analytics row, no breach log line) with the suite green
    (#14086 F4). pinned end to end at the analytics row below.
    """
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    clock["t"] += 0.5
    stages.note("dispatch")

    # OPEN timeline: ABSENT rather than empty — the parts cannot sum to a total
    # that has not closed yet, and an empty table reads as "measured, free".
    assert "pre_handler_parts" not in stages.snapshot()

    clock["t"] += 0.5
    stages.mark(STAGE_EMBED_GET)
    view = stages.snapshot()
    assert view["pre_handler_parts"] == {"dispatch": 500.0, "other": 500.0}
    assert view["pre_handler_parts"] == stages.parts_ms()
    assert sum(view["pre_handler_parts"].values()) == pytest.approx(
        view["stages_ms"]["pre_handler"], abs=0.2)


def test_an_unmeasured_pre_handler_publishes_no_part_table_at_all(monkeypatch):
    """ABSENT beats an empty table: "no boundary observed" ≠ "observed, free".

    ⛔ THE PART MUST BE NON-ZERO **AND** THE READ PATH MUST BE UNSTARTED for this
    row to be about the ``_armed`` gate (#14086 review, round 2 P3). The previous
    version marked under a frozen clock, so every part was ``0.0`` and
    ``_published``'s ``ms > 0.0`` filter produced the absence by itself: deleting
    the gate from BOTH ``parts_ms()`` and ``snapshot()`` left it green, i.e. the
    row could not fail for the reason it names. Here a note accrues 500 ms with
    NO mark, which is the real unmeasured state (the ``middleware``/``dispatch``
    notes land before the handler's first mark), so the gate is the only thing
    producing the absence.
    """
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    clock["t"] += 0.5
    stages.note("dispatch")          # accrued, but the read path has NOT started
    assert stages._parts == {"dispatch": 500.0}, (
        "the fixture stopped accruing a part — this row would be vacuous again "
        f"(internal parts: {stages._parts!r})")
    assert stages.parts_ms() == {}
    with request_stages(stages):
        view = stage_view()
    assert view is not None and "pre_handler_parts" not in view
    assert "pre_handler" not in view["stages_ms"]


def test_the_breach_row_publishes_the_decomposition_and_voids_it_on_a_leak(monkeypatch):
    """The prop NAME and the emit site's closed-vocabulary guard, end to end.

    `snapshot()` is one hop from the analytics row: `_emit_wait_bound_breach`
    re-validates every part name and drops the WHOLE prop when one is outside
    the vocabulary, so the guard and the carrier have to be pinned together.
    """
    from tortoise import hosted_api as ha

    captured: dict = {}
    monkeypatch.setattr(ha, "_track_analytics_event",
                        lambda org, ev, props: captured.update(props=dict(props)))
    monkeypatch.setattr(
        "tortoise.monitoring.control_plane_worker",
        lambda _name: type("W", (), {"submit": staticmethod(
            lambda fn: (fn(), _Done())[1])})())

    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    clock["t"] += 0.5
    stages.note("dispatch")
    clock["t"] += 0.5
    stages.mark(STAGE_EMBED_GET)

    ha._emit_wait_bound_breach("org", "/v1/search", "GET", 24000,
                               stages=stages.snapshot())
    assert captured["props"]["read_pre_handler_parts"] == {
        "dispatch": 500.0, "other": 500.0}

    captured.clear()
    leaked = stages.snapshot()
    leaked["pre_handler_parts"] = dict(leaked["pre_handler_parts"],
                                       not_a_part=1.0)
    ha._emit_wait_bound_breach("org", "/v1/search", "GET", 24000,
                               stages=leaked)
    assert "read_pre_handler_parts" not in captured["props"], (
        "one unknown part must void the whole prop — the analytics lake is a "
        "top-level-key filter, so a key no reader groups on must never be "
        "published there")


def test_an_unbound_note_is_a_noop_and_publishes_nothing():
    note("dispatch")          # no timeline bound — must not raise
    assert stage_view() is None


def test_the_binding_carries_the_note_into_the_handler_task(monkeypatch):
    """The parts are noted on the LOOP, but the timeline is the seam's own."""
    clock = {"t": 0.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])
    stages = begin(started_at=0.0)
    with request_stages(stages):
        clock["t"] += 0.4
        note("dispatch")
    # Still open (the read never started), so nothing is published yet.
    assert stages.parts_ms() == {}
    stages.mark(STAGE_EMBED_GET)
    assert stages.parts_ms()["dispatch"] == pytest.approx(400.0, abs=1.0)


# ── 5. the wiring ───────────────────────────────────────────────────────────

def _noted_parts_in(path: Path) -> set[str]:
    """Every literal part name passed to a ``note(...)`` call in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        fn = node.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
        if name not in ("note", "_note_stage"):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            found.add(arg.value)
    return found


def test_hosted_api_notes_every_boundary_it_owns():
    """A decomposition nobody feeds is a confident zero.

    ``hosted_api`` owns four of the five boundaries (``other`` is the
    remainder the timeline fills itself). Missing one is not a crash — it is a
    part that silently never appears, i.e. the blindness this change removes.
    """
    found = _noted_parts_in(_HOSTED)
    assert found == {"middleware", "dispatch", "sdk_open", "read_submit"}, (
        f"hosted_api notes {sorted(found)}; expected the four boundaries it owns")



def test_require_scope_notes_the_dispatch_boundary_before_any_early_return(
        monkeypatch):
    """Boundary 2 must be noted ABOVE ``_require_scope``'s early returns.

    The set-equality row above is a STATIC scan, so it stays green when
    ``_note_stage("dispatch")`` is moved below
    ``if org.get("legacy_full_access") or org.get("key_id") is None: return``
    (``_require_scope``'s early-return guard in ``hosted_api.py``, taken for a
    legacy or ownerless key): the literal is still in the file, while the note
    never runs for the repo's own fixture org
    (``tests/test_hosted_api.py``'s module-level org seed sets
    ``legacy_full_access: True``). The whole arrival → SDK-open interval is
    then published as ``sdk_open`` — a six-second loop wait reads as a
    six-second graph call, and the fix that follows is the wrong one (#10893).
    This row DRIVES the boundary instead of scanning for it.
    """
    from tortoise import hosted_api as ha

    clock = {"t": 1000.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    stages = begin(started_at=990.0)
    clock["t"] += 0.010
    with request_stages(stages):
        # The legacy/session-auth arm is the FIRST return, so a note placed
        # after it is unreachable for every legacy key.
        ha._require_scope({"legacy_full_access": True}, "graphs:read",
                           "search")
    stages.mark(STAGE_EMBED_GET)

    parts = stages.parts_ms()
    assert "dispatch" in parts, (
        "`_require_scope` returned without noting the `dispatch` boundary — a "
        "note placed below its legacy/session-auth early return never runs, so "
        "every legacy-key request's arrival → SDK-open wait is published as "
        "`sdk_open` (the attribution that picks the wrong fix)")
    assert set(parts) == {"dispatch"}, (
        f"the legacy arm closed {sorted(parts)} — `_require_scope` notes ONLY "
        "the dispatch boundary, so a second part here means the note moved to "
        "another boundary's site")
    # ⛔ The MAGNITUDE is deliberately not asserted HERE. On this arm the note
    # is inside a call the fixture cannot instrument, so `dispatch` is
    # `now - started_at` by construction: 10_010 ms under every placement that
    # keeps the presence assert above green — there is no separating mutant, and
    # a row that cannot red is not evidence (#14086 review, P2). The magnitude
    # IS pinned, discriminatingly, by
    # `test_the_dispatch_note_is_the_FIRST_statement_of_require_scope` below:
    # its fixture makes every `org.get` cost clock, so a note moved below the
    # early-return guard lands on a different number while presence stays green.


def test_the_dispatch_note_is_the_FIRST_statement_of_require_scope(
        monkeypatch):
    """The `dispatch` note must close the boundary BEFORE any org read.

    Why a second row: the legacy-arm row above pins only PRESENCE, and its
    magnitude is fixed by construction. `note("dispatch")` sits above
    ``_require_scope``'s early returns for that reason, but nothing stopped it
    being moved BELOW them while a PRESENCE assert stayed green. This row
    separates the placements on the MAGNITUDE: the org mapping costs 3 s of fake
    clock per `.get`, the guard reads it twice, so a note below the guard reports
    16_000 ms where the first-statement note reports 10_000 ms.

    Verified non-vacuous (executed): moving `_note_stage("dispatch")` in
    `_require_scope` below `if org.get("legacy_full_access") or
    org.get("key_id") is None:` reds this row on the MAGNITUDE
    (`assert 16000.0 == 10000.0 ± 0.5`) while THIS row's presence check stays
    GREEN — the note still fires for a scoped key, so only the value moves.
    That relative position is the discrimination the legacy row's
    by-construction magnitude assertion could not provide, because there the
    note either fires at the one reachable instant or not at all. (The sibling
    legacy row also reds under that mutant, but on PRESENCE: a legacy key's
    guard returns before a note placed below it.)
    """
    from tortoise import hosted_api as ha

    clock = {"t": 1000.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    class _CostlyScopes(dict):
        """A scope mapping whose every read costs 3 s of the fake clock."""

        def get(self, key, default=None):
            clock["t"] += 3.0
            return super().get(key, default)

    org = _CostlyScopes({"key_id": "k_10893", "legacy_full_access": False,
                         "scopes": ["graphs:read"]})

    stages = begin(started_at=990.0)
    with request_stages(stages):
        # A SCOPED key: the legacy/session-auth early return is NOT taken, so
        # the note runs under either placement and only its POSITION differs.
        ha._require_scope(org, "graphs:read", "search")
    stages.mark(STAGE_EMBED_GET)

    parts = stages.parts_ms()
    assert "dispatch" in parts, (
        "the `dispatch` boundary was never closed for a scoped key")
    assert parts["dispatch"] == pytest.approx(10_000.0, abs=0.5), (
        f"the `dispatch` boundary closed at {parts['dispatch']:.1f} ms on a "
        "10_000 ms arrival → guard window: the note fired AFTER "
        "`_require_scope` read the org, so every scoped request's "
        "credential-check time is published under a part that did not spend "
        "it (the attribution that picks the wrong fix, #10893)")


def test_the_analytics_prop_is_allowlisted():
    """An unregistered prop is stripped in silence (#3821)."""
    from tortoise import hosted_api as ha
    assert "read_pre_handler_parts" in ha._ALLOWED_ANALYTICS_PROPS


class _Done:
    """Stand-in for the futures `_emit_wait_bound_breach` tracks."""

    def add_done_callback(self, _cb):
        return None

    def cancelled(self):
        return False

    def exception(self):
        return None


def test_the_log_suffix_carries_the_decomposition():
    from tortoise.read_stages import log_suffix
    view = {"stage": "embed_get",
            "stages_ms": {"pre_handler": 6000.0, "embed_get": 900.0},
            "pre_handler_parts": {"dispatch": 5996.5}}
    line = log_suffix(view)
    assert "pre_handler_parts=" in line
    assert "5996.5" in line
    # …and an unbound timeline keeps the pre-#10893 shape byte for byte.
    assert log_suffix(None) == ""
    assert log_suffix({}) == ""
    assert "pre_handler_parts" not in log_suffix(
        {"stage": "retrieval", "stages_ms": {"retrieval": 10.0}})


# ── 4b. one published view is ONE observation ───────────────────────────────

class _CountingLock:
    """A ``threading.Lock`` that records how many times it was ACQUIRED.

    A lock is the instrument here, not a clock: the defect is "three readings
    taken at three different instants", so the count of acquisitions is the
    observable that separates the fixed construction from the broken one
    without a race the test would have to win.
    """

    def __init__(self) -> None:
        self._inner = threading.Lock()
        self.acquired = 0

    def __enter__(self):
        self.acquired += 1
        return self._inner.__enter__()

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)


# ── 5b. the MCP lane: dispatch is closed at the inner handoff (#14135) ─────

#: The driven MCP lane's deterministic stage intervals. Distinct on purpose so
#: a runtime placement error cannot hide behind equal numbers.
_MCP_PREAMBLE_S = 0.007
_MCP_DISPATCH_S = 0.121
_MCP_OTHER_S = 0.053

_MCP_TOOL_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "X-Tortoise-Capture": "1",
}


def _parse_mcp_body(text: str):
    """Parse an MCP Streamable-HTTP body, SSE-framed or plain JSON."""
    if text.startswith("event:") or "\ndata: " in text:
        for line in text.splitlines():
            if line.startswith("data: "):
                frame = json.loads(line[len("data: "):])
                # Discovery can emit tools/list_changed before the response.
                if frame.get("id") == 1:
                    return frame
        return None
    return json.loads(text)


def _post_mcp_tool(tc, key, tool, arguments):
    r = tc.post(
        "/mcp/",
        headers={**_MCP_TOOL_HEADERS, "Authorization": f"Bearer {key}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    assert r.status_code == 200, r.text
    body = _parse_mcp_body(r.text)
    assert body is not None, r.text
    return body


def _wait_breach(seen, ha, tool_name, timeout=5.0):
    """Wait for the breach event sink to publish this tool's row."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        breach = [p for e, p in list(seen)
                  if e == ha._TRANSPORT_WAIT_BOUND_EVENT
                  and p.get("tool_name") == tool_name]
        if breach:
            return breach
        time.sleep(0.01)
    return []


def _drain_mcp_dispatch(ms, timeout=15.0):
    """Wait for the abandoned MCP dispatch to finish after releasing a hold."""
    deadline = time.monotonic() + timeout
    while ms._pending_mcp_wait_bound and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not ms._pending_mcp_wait_bound, (
        "the abandoned MCP dispatch did not finish after its hold was released: "
        f"{ms._pending_mcp_wait_bound!r}")


class _StageClock:
    """A request-local read_stages clock; never mutates the process clock."""

    def __init__(self):
        self.now = 0.0
        self.anchored_at = None

    def monotonic(self):
        return self.now

    def anchor(self, started_at):
        self.anchored_at = started_at
        self.now = started_at + _MCP_PREAMBLE_S

    def advance(self, seconds):
        self.now += seconds


def _install_stage_clock(monkeypatch):
    """Anchor a fake `read_stages` clock at transport arrival and mark two
    deterministic intervals: immediately before the inner FastMCP callback and
    on entry to the original core path."""
    from tortoise import mcp_server as ms

    clock = _StageClock()
    timelines: list = []
    real_begin = rs.begin

    def _anchored_begin(started_at=None):
        if started_at is None:
            started_at = time.monotonic()
        clock.anchor(started_at)
        timeline = real_begin(started_at)
        timelines.append(timeline)
        return timeline

    monkeypatch.setattr(rs, "time", clock)
    monkeypatch.setattr(rs, "begin", _anchored_begin)

    real_core = ms._original_call_tool

    async def _core_spy(name, arguments=None, *, version=None,
                        run_middleware=True):
        if not run_middleware:
            clock.advance(_MCP_OTHER_S)
        return await real_core(name, arguments, version=version,
                               run_middleware=run_middleware)

    monkeypatch.setattr(ms, "_original_call_tool", _core_spy)

    real_inner = ms.mcp.call_tool

    async def _inner_spy(name, arguments=None, *, version=None,
                         run_middleware=True):
        if not run_middleware:
            clock.advance(_MCP_DISPATCH_S)
        return await real_inner(name, arguments, version=version,
                                run_middleware=run_middleware)

    monkeypatch.setattr(ms.mcp, "call_tool", _inner_spy)
    return clock, timelines


@contextlib.contextmanager
def _mounted_authenticated_mcp(tmp_path, monkeypatch):
    """Authenticated HTTP MCP over a disposable tenant and graph."""
    import uuid
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tests.test_hosted_api import (
        _patch_tortoise_sdk_init,
        _pin_db_path,
        _restore_db_path,
        _restore_tortoise_sdk_init,
    )
    from tortoise import embed_seam, monitoring
    from tortoise import hosted_api as ha
    from tortoise import mcp_server as ms

    # These tests need the *transport* to expire first. The interactive
    # worker (#16804) and dense query (#16684) now normally finish earlier,
    # returning a lane error or a partial search instead of a transport refusal.
    # Keep both real workers and the collector, with later test deadlines.
    offload = monitoring.run_control_plane_call

    async def _offload(fn, *, op, **kwargs):
        if op.startswith(("mcp.read.", "mcp.write.")):
            kwargs["timeout"] = 20.0
        return await offload(fn, op=op, **kwargs)

    monkeypatch.setattr(monitoring, "run_control_plane_call", _offload)
    monkeypatch.setattr(embed_seam, "resolve_query_embed_budget_s", lambda **kw: 20.0)

    db_path = str(tmp_path / "issue-14135.db")
    orig_init = _patch_tortoise_sdk_init(db_path)
    prev_db = _pin_db_path(db_path)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    try:
        reg = ha._make_sdk(namespace="registry")
        org = reg._org_create(f"issue14135-{uuid.uuid4().hex[:8]}")
        key = reg._apikey_create(org["id"], "issue-14135")["api_key"]
        mcp_app = ms.create_http_app(allowed_origins=[], _registry_sdk=reg)

        @asynccontextmanager
        async def _lifespan(_parent):
            async with mcp_app.lifespan(mcp_app):
                yield

        parent = Starlette(lifespan=_lifespan,
                           routes=[Mount("/mcp", app=mcp_app)])
        parent.add_middleware(ha.WaitBoundMiddleware)
        with TestClient(parent, raise_server_exceptions=False) as tc:
            yield tc, org, key, ha, ms
    finally:
        _restore_db_path(prev_db)
        _restore_tortoise_sdk_init(orig_init)


@pytest.fixture
def authenticated_mcp(tmp_path, monkeypatch):
    """Authenticated HTTP MCP over a disposable tenant and graph."""
    with _mounted_authenticated_mcp(tmp_path, monkeypatch) as mounted:
        yield mounted


@contextlib.contextmanager
def _json_response_mounted_mcp(tmp_path, monkeypatch):
    """The mounted authenticated app in FastMCP's one-response JSON mode.

    The locked FastMCP 4.2.9 transport factory reads
    ``fastmcp.settings.json_response`` when ``http_app`` is given no explicit
    option, so the process setting is selected BEFORE the app is constructed
    and restored on every exit — normal or error.
    """
    import fastmcp

    before = fastmcp.settings.json_response
    fastmcp.settings.json_response = True
    try:
        with _mounted_authenticated_mcp(tmp_path, monkeypatch) as mounted:
            yield mounted
    finally:
        fastmcp.settings.json_response = before


def _assert_published_parts(parts):
    assert set(parts) == {"middleware", "dispatch", "other"}, parts
    assert parts["middleware"] == pytest.approx(_MCP_PREAMBLE_S * 1000.0, abs=0.2)
    assert parts["dispatch"] == pytest.approx(_MCP_DISPATCH_S * 1000.0, abs=0.2)
    assert parts["other"] == pytest.approx(_MCP_OTHER_S * 1000.0, abs=0.2)


@pytest.mark.parametrize("extra_arguments", [{}, {"graph": "default"}],
                         ids=["implicit-graph", "explicit-default"])
def test_mcp_search_breach_attributes_dispatch_and_other(
        authenticated_mcp, force_embedder_on, monkeypatch, extra_arguments):
    """An authenticated MCP search breach names `dispatch` and `other`.

    The request drives the real mounted MCP app through the real wait-bound
    code. A bounded hold in query encoding makes the breach land while
    `embed_encode` is open; the request-local clock gives the interval before
    the inner handoff and the interval on entry to the original core path
    different, known values. The wire refusal carries the stage and no parts.
    """
    import tortoise.embed_seam as es

    tc, _org, key, ha, ms = authenticated_mcp
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 1.5)
    clock, timelines = _install_stage_clock(monkeypatch)
    seen: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org_id, ev, props: seen.append((ev, dict(props))))

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_encode = es.encode_query

    def _held_encode(text):
        entered.set()
        if not release.wait(15.0):
            raise AssertionError("test never released the encode hold")
        try:
            return real_encode(text)
        finally:
            finished.set()

    monkeypatch.setattr(es, "encode_query", _held_encode)
    arguments = {"query": "pre handler timing", "limit": 3, **extra_arguments}
    try:
        body = _post_mcp_tool(tc, key, "tortoise_search", arguments)
        breaches = _wait_breach(seen, ha, "tortoise_search")
        assert body["result"]["isError"] is True, body
        data = body["result"]["structuredContent"]["error"]["data"]
        assert len(breaches) == 1, breaches
        props = breaches[0]
        stage = props.get("read_stage")
        assert entered.is_set(), (
            "the breach did not reach the held query encoding (setup timeout "
            f"or wrong handoff — not evidence for the dispatch boundary): {props}")
        assert stage == STAGE_EMBED_ENCODE, props
        parts = props.get("read_pre_handler_parts")
        assert parts, f"the MCP breach published no pre_handler parts: {props}"
        _assert_published_parts(parts)
        total = (props.get("read_stages_ms") or {}).get("pre_handler")
        assert total is not None, props
        assert sum(parts.values()) == pytest.approx(total, abs=0.2)
        assert data.get("stage") == STAGE_EMBED_ENCODE, data
        assert "pre_handler_parts" not in data, data
        assert "pre_handler_parts" not in json.dumps(body)
        assert clock.anchored_at is not None
        assert timelines[-1].snapshot()["pre_handler_parts"] == parts

        # Serialized wire_snapshot() is identical with and without the note at
        # identical stage times; the parts are telemetry only.
        def _wire(with_note):
            base = 5000.0
            clock.now = base
            stages = rs.ReadStages(started_at=base)
            clock.now = base + _MCP_DISPATCH_S
            if with_note:
                stages.note("dispatch")
            clock.now = base + _MCP_DISPATCH_S + _MCP_OTHER_S
            stages.mark(STAGE_EMBED_ENCODE)
            return json.dumps(stages.wire_snapshot(), sort_keys=True)

        assert _wire(True) == _wire(False)
    finally:
        release.set()
        if entered.is_set():
            assert finished.wait(15.0), "the held encode never finished"
    _drain_mcp_dispatch(ms)

    # A fresh unmarked request gets no decomposition.
    plain = _post_mcp_tool(tc, key, "tortoise_discover_tools", {})
    assert plain["result"].get("isError") is not True, plain
    assert len(timelines) == 2, timelines
    assert timelines[-1].snapshot().get("pre_handler_parts") is None
    assert timelines[-1].wire_snapshot() is None


def test_mcp_capture_breach_attributes_gates_without_storing_session(
        authenticated_mcp, monkeypatch):
    """A recording-disabled capture breach names `capture_gates`, publishes
    the two controlled parts, leaks nothing to the refusal and stores no
    Session even after the held policy check is released."""
    import uuid

    tc, org, key, ha, ms = authenticated_mcp
    tid = org["id"]
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 1.5)
    ha._update_onboarding_state(tid, session_recording=False)
    assert ha._get_onboarding_state(tid).get("session_recording") is False
    clock, timelines = _install_stage_clock(monkeypatch)
    seen: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org_id, ev, props: seen.append((ev, dict(props))))

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    async def _held_policy(_org):
        entered.set()
        if not release.wait(15.0):
            raise AssertionError("test never released the policy hold")
        try:
            return (False, "team", {})
        finally:
            finished.set()

    monkeypatch.setattr(ha, "_session_recording_allowed_off_loop", _held_policy)
    session_id = f"s-14135-{uuid.uuid4().hex[:8]}"
    try:
        body = _post_mcp_tool(
            tc, key, "tortoise_write_tool",
            {"name": "capture_session", "arguments": {
                "conversation": [{"role": "user", "content": "timing"}],
                "session_id": session_id}})
        breaches = _wait_breach(seen, ha, "tortoise_write_tool")
        assert body["result"]["isError"] is True, body
        data = body["result"]["structuredContent"]["error"]["data"]
        assert len(breaches) == 1, breaches
        props = breaches[0]
        stage = props.get("read_stage")
        assert entered.is_set(), (
            "the breach did not reach the held policy check (setup timeout "
            f"or wrong capture gate — not evidence): {props}")
        assert stage == STAGE_CAPTURE_GATES, props
        parts = props.get("read_pre_handler_parts")
        assert parts, f"the capture breach published no pre_handler parts: {props}"
        _assert_published_parts(parts)
        total = (props.get("read_stages_ms") or {}).get("pre_handler")
        assert total is not None, props
        assert sum(parts.values()) == pytest.approx(total, abs=0.2)
        assert data.get("stage") == STAGE_CAPTURE_GATES, data
        assert "pre_handler_parts" not in data, data
        assert "pre_handler_parts" not in json.dumps(body)
        assert clock.anchored_at is not None
        assert timelines[-1].snapshot()["pre_handler_parts"] == parts
    finally:
        release.set()
        if entered.is_set():
            assert finished.wait(15.0), "the held policy check never finished"
    _drain_mcp_dispatch(ms)

    # The disabled verdict raises before any Session write, even after release.
    sdk = ha._make_sdk(namespace=tid)
    try:
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s:Session {id:$sid}) RETURN count(s)",
            params={"sid": session_id}).result_set
    finally:
        sdk.close()
    assert rows and rows[0][0] == 0, (
        f"a Session was stored for a recording-disabled capture: {rows}")

    # A fresh unmarked request gets no decomposition.
    plain = _post_mcp_tool(tc, key, "tortoise_discover_tools", {})
    assert plain["result"].get("isError") is not True, plain
    assert len(timelines) == 2, timelines
    assert timelines[-1].snapshot().get("pre_handler_parts") is None
    assert timelines[-1].wire_snapshot() is None


def test_snapshot_is_one_lock_acquisition_and_one_consistent_observation(monkeypatch):
    """``snapshot()`` must not publish a decomposition the total does not contain.

    ⛔ THE DEFECT (#14086 review, P2). ``snapshot()`` composed ``current()``,
    ``spent_ms()`` and ``parts_ms()`` — three accessors, each taking ``_lock``
    separately. A ``mark()`` landing between the second and the third call
    published ``pre_handler_parts`` under a ``stages_ms`` that did not contain
    ``pre_handler``: a decomposition with no total, and the exact drift this
    file's item 1 ("the sum, by construction") exists to prevent — reached
    without touching the accumulation. The ``note()``/``mark()`` cursor is shared
    by design, so the window is not hypothetical: it opens on the first mark of
    every read the timeline observes.

    Non-vacuity: composing the three accessors again (the pre-fix body) makes
    the first assertion read 3 acquisitions instead of 1, and the containment
    assertion can then publish parts whose total is absent.
    """
    clock = {"t": 1000.0}
    monkeypatch.setattr(rs.time, "monotonic", lambda: clock["t"])

    stages = begin(started_at=990.0)
    clock["t"] += 0.25
    stages.note("dispatch")
    clock["t"] += 0.5
    stages.mark(STAGE_EMBED_GET)   # closes `pre_handler`, banks the remainder
    clock["t"] += 0.25
    stages.mark(rs.STAGE_RETRIEVAL)

    stages._lock = _CountingLock()
    before = stages._lock.acquired
    view = stages.snapshot()

    assert stages._lock.acquired - before == 1, (
        "snapshot() took the lock "
        f"{stages._lock.acquired - before} times — the three readings of one "
        "timeline were not one observation (#14086 review, P2)")
    # …and the published view is internally consistent: every part belongs to a
    # total the same view publishes.
    assert view["pre_handler_parts"], "the decomposition must still be published"
    assert "pre_handler" in view["stages_ms"], (
        "published `pre_handler_parts` with no `pre_handler` total — the "
        "decomposition has nothing to add up to")
    assert (sum(view["pre_handler_parts"].values())
            == pytest.approx(view["stages_ms"]["pre_handler"], abs=0.2)), (
        "the parts do not sum to the total they were published beside")


# ── 5c. #16154: real MCP refusals distinguish queue from in-flight call ──

class _MCPGateBacking:
    """First encode blocks until released; later encodes answer at once."""

    name = "mcp-gate"

    def __init__(self) -> None:
        self.first_entered = threading.Event()
        self.release_first = threading.Event()
        self.later_call = threading.Event()
        self._lock = threading.Lock()
        self._calls = 0
        self.calls: list[list[str]] = []

    def encode(self, texts, *, timeout_s=None):
        with self._lock:
            n = self._calls
            self._calls += 1
            self.calls.append(list(texts))
        if n == 0:
            self.first_entered.set()
            if not self.release_first.wait(15.0):
                raise AssertionError("test never released the held encode")
        else:
            self.later_call.set()
        return [[0.125] for _ in texts]

    def close(self) -> None:
        return None

    def describe(self) -> dict:
        return {"backing": self.name}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("tortoise_search", {"query": "mcp timing sentinel", "limit": 3}),
     ("tortoise_search", {"mode": "issue_insight", "title": "mcp timing sentinel",
                          "body": "lookup body sentinel", "limit": 2})],
    ids=["search", "issue-lookup"],
)
def test_mcp_search_and_issue_lookup_breach_distinguishes_queue_and_call(
        authenticated_mcp, force_embedder_on, monkeypatch, caplog,
        tool, arguments):
    """Real mounted MCP refusal for both query methods and both holds: a held
    queue and a held backing call produce distinct warning numbers while the
    serialized refusal, analytics selection and single counter are unchanged."""
    import asyncio

    from tortoise import embed_seam as es
    from tortoise import monitoring

    tc, org, key, ha, ms = authenticated_mcp
    identity_sentinel = org["id"]
    # #16154: the first in-process encode can spend the optional dependency's
    # import longer than the short transport limit below. Prepare one distinct
    # synthetic input through that real path BEFORE the timed calls, require a
    # vector, and retire the temporary collector on every exit; the preparation
    # is not one of the measured requests.
    try:
        prepared = es.encode_query("mcp encoder preparation 16154")
        assert prepared is not None, (
            "the deterministic encoder returned no preparation vector")
    finally:
        es.install_backing(None)
    inner_wait_s = 1.5
    setup_guard_s = 8.0
    outer_guard_s = 11.0
    request_join_s = 12.5
    sentinel = (
        arguments["query"] if "query" in arguments
        else " ".join((arguments["title"], arguments["body"])))
    ha_mcp_auth = ha._mcp_auth
    real_await = ha_mcp_auth.await_under_wait_bound
    real_hold = ms._hold_mcp_dispatch_after_request
    monkeypatch.setattr(ha_mcp_auth, "_TRANSPORT_WAIT_BOUND_S", inner_wait_s)
    seen: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org_id, ev, props: seen.append((ev, dict(props))))

    observed = {}
    for hold in ("queued", "running"):
        caplog.clear()
        seen.clear()
        backing = _MCPGateBacking()
        es.install_backing(backing)
        blocker = None
        blocker_done = threading.Event()
        blocker_state: dict = {}
        response: dict = {}
        late: dict = {"tasks": [], "done": threading.Event()}
        probe_lock = threading.Lock()
        probe = {
            "outer_waits": 0,
            "inner_waits": 0,
            "outer_timed_out": False,
            "setup_error": None,
            "observed": False,
            "inner_expired": False,
            "inner_returned": False,
            "inner_live_at_timeout": False,
            "inner_error": None,
        }

        def _observe_hold(task, *, _late=late, _real_hold=real_hold):
            _late["tasks"].append(task)

            def _completed(t):
                _late["cancelled"] = t.cancelled()
                try:
                    _late["error"] = t.exception()
                except BaseException as exc:  # pragma: no cover
                    _late["error"] = exc
                finally:
                    _late["done"].set()

            task.add_done_callback(_completed)
            _real_hold(task)

        async def _ordered_wait(task, timeout, *, reference, owner=None,
                                on_starved=None, budget_state=None,
                                _probe_lock=probe_lock, _probe=probe,
                                _backing=backing, _blocker_done=blocker_done,
                                _hold=hold):
            # The outer HTTP wait gets a finite guard with room for the setup
            # guard plus the short inner wait and reply, all shorter than the
            # backing's fail-safe. The inner wait starts its short measurement
            # only after this request's own input is held in the intended state.
            if on_starved is not None or budget_state is not None:
                with _probe_lock:
                    _probe["outer_waits"] += 1
                try:
                    return await real_await(
                        task, outer_guard_s, reference=reference, owner=owner,
                        on_starved=on_starved, budget_state=budget_state)
                except TimeoutError:
                    with _probe_lock:
                        _probe["outer_timed_out"] = True
                    raise

            with _probe_lock:
                _probe["inner_waits"] += 1
            loop = asyncio.get_running_loop()
            deadline = loop.time() + setup_guard_s
            failure = None
            witnessed = False
            while loop.time() < deadline:
                if task.done():
                    failure = (
                        "the dispatch completed before its input was observed")
                    break
                if _backing.release_first.is_set():
                    failure = (
                        "the held backing was released before its input was "
                        "observed")
                    break
                if _blocker_done.is_set():
                    failure = (
                        "the held blocker ended before the input was observed")
                    break
                if _hold == "queued":
                    collector = es._collector
                    if collector is not None:
                        # Brief synchronized queue observation; never held
                        # across an await, and yields to the event loop below.
                        with collector._wakeup:
                            witnessed = any(
                                sentinel in ticket.text
                                for ticket in collector._queue)
                    if witnessed:
                        break
                else:
                    if _backing.first_entered.is_set():
                        with _backing._lock:
                            first_batch = (
                                list(_backing.calls[0])
                                if _backing.calls else [])
                        if any(sentinel in text for text in first_batch):
                            witnessed = True
                            break
                        failure = (
                            "the first held backing batch did not contain this "
                            "request's input")
                        break
                await asyncio.sleep(0.005)
            if not witnessed and failure is None:
                failure = (
                    "the request input never reached its held state within the "
                    f"{setup_guard_s}s setup guard")
            if task.done() and failure is None:
                failure = (
                    "the dispatch had already finished when its inner wait "
                    "began")
            with _probe_lock:
                if witnessed and failure is None:
                    _probe["observed"] = True
                elif failure is not None and _probe["setup_error"] is None:
                    _probe["setup_error"] = failure
            try:
                result = await real_await(
                    task, inner_wait_s, reference=reference, owner=owner,
                    on_starved=on_starved, budget_state=budget_state)
            except TimeoutError:
                with _probe_lock:
                    _probe["inner_expired"] = True
                    _probe["inner_live_at_timeout"] = not task.done()
                raise
            except BaseException as exc:
                with _probe_lock:
                    _probe["inner_error"] = repr(exc)
                raise
            else:
                with _probe_lock:
                    _probe["inner_returned"] = True
                return result

        request_thread = None
        try:
            ms._hold_mcp_dispatch_after_request = _observe_hold
            ha_mcp_auth.await_under_wait_bound = _ordered_wait
            if hold == "queued":
                blocker_text = "mcp-blocker"

                def _run_blocker(_state=blocker_state,
                                 _done=blocker_done,
                                 _text=blocker_text) -> None:
                    try:
                        _state["result"] = es.encode_query(_text)
                    except BaseException as exc:
                        _state["error"] = exc
                    finally:
                        _done.set()

                blocker = threading.Thread(target=_run_blocker, daemon=True)
                blocker.start()
                assert backing.first_entered.wait(10.0), (
                    "the MCP blocker never entered the backing")
                assert not blocker_done.is_set(), (
                    "the MCP blocker ended before the request started")
                with backing._lock:
                    assert backing.calls and any(
                        blocker_text in text for text in backing.calls[0]), (
                        "the blocker input was not in service", backing.calls)

            def _request(response=response) -> None:
                try:
                    response["body"] = _post_mcp_tool(tc, key, tool,
                                                      arguments)
                except BaseException as exc:
                    response["error"] = exc

            baseline_counts = monitoring.wait_bound_breach_counts()["total"]
            with caplog.at_level("WARNING"):
                request_thread = threading.Thread(target=_request, daemon=True)
                request_thread.start()
                request_thread.join(timeout=request_join_s)
                assert not request_thread.is_alive(), (
                    f"the {tool}/{hold} request did not finish within "
                    f"{request_join_s}s")

            with probe_lock:
                outcome = dict(probe)
            assert outcome["outer_waits"] == 1, outcome
            assert outcome["inner_waits"] == 1, outcome
            assert outcome["outer_timed_out"] is False, (
                f"the outer HTTP wait expired before the inner refusal for "
                f"{tool}/{hold}: {outcome}")
            assert outcome["setup_error"] is None, (
                f"{tool}/{hold} ordering failed: {outcome['setup_error']}")
            assert outcome["observed"] is True, outcome
            assert outcome["inner_expired"] is True, (
                f"the held dispatch did not expire at the inner wait for "
                f"{tool}/{hold}: {outcome}")
            assert outcome["inner_returned"] is False, outcome
            assert outcome["inner_live_at_timeout"] is True, (
                f"the dispatch was not still live when the inner wait expired "
                f"for {tool}/{hold}: {outcome}")
            assert outcome["inner_error"] is None, outcome

            assert "error" not in response, response
            body = response["body"]
            assert body["result"]["isError"] is True, body
            data = body["result"]["structuredContent"]["error"]["data"]
            assert data.get("stage") == STAGE_EMBED_ENCODE, data
            rendered_body = json.dumps(body)
            assert "encode_timing" not in rendered_body
            assert "pre_handler_parts" not in rendered_body
            assert "sentinel" not in rendered_body
            assert identity_sentinel not in rendered_body

            warnings = [r.getMessage() for r in caplog.records
                        if "transport wait bound" in r.getMessage()]
            assert len(warnings) == 1, (
                f"expected one wait-bound warning for {tool}/{hold}, got "
                f"{warnings}")
            warning = warnings[0]
            assert "encode_timing=" in warning, warning
            assert "sentinel" not in warning
            assert identity_sentinel not in warning
            match = re.search(
                r"encode_timing=\{'total_ms': [0-9.]+, "
                r"'queue_ms': ([0-9.]+), 'call_ms': ([0-9.]+), "
                r"'other_ms': [0-9.]+\}", warning)
            assert match, warning
            queue_ms, call_ms = float(match.group(1)), float(match.group(2))

            breaches = _wait_breach(seen, ha, tool)
            assert len(breaches) == 1, breaches
            props = breaches[0]
            assert "encode_timing" not in props
            rendered_props = json.dumps(props)
            assert "sentinel" not in rendered_props
            assert identity_sentinel not in rendered_props
            assert set(props) <= ha._ALLOWED_ANALYTICS_PROPS
            after_counts = monitoring.wait_bound_breach_counts()["total"]
            assert after_counts - baseline_counts == 1, (
                f"one refused MCP request counted "
                f"{after_counts - baseline_counts} times")
            observed[hold] = (queue_ms, call_ms)

            assert not backing.release_first.is_set(), (
                f"the held backing was released before the refusal for "
                f"{tool}/{hold}")
            if hold == "queued":
                assert blocker is not None and blocker.is_alive(), (
                    f"the held blocker ended before the refusal for {tool}")
                assert not blocker_done.is_set(), (
                    f"the held blocker completed before the refusal for {tool}")
            assert not late["done"].is_set(), (
                f"the abandoned dispatch completed before the hold was released "
                f"for {tool}/{hold}")

            backing.release_first.set()
            if blocker is not None:
                blocker.join(timeout=10.0)
                assert not blocker.is_alive(), (
                    "the held blocker did not finish after release")
                assert "error" not in blocker_state, blocker_state
                assert blocker_state.get("result") is not None, blocker_state
            # #16154: a final refusal that wins while the query was pending
            # omits its model input. The abandoned dispatch still completes
            # NORMALLY (no exception, not cancelled) and the refused text
            # never reaches the backing.
            assert late["done"].wait(15.0), (
                f"the abandoned MCP dispatch never completed for {tool}/{hold}")
            assert late["tasks"], "no abandoned MCP dispatch task was observed"
            assert late.get("cancelled") is False, late
            assert late.get("error") is None, late
            _drain_mcp_dispatch(ms)
            if hold == "queued":
                assert not backing.later_call.is_set(), (
                    f"a finally-refused pending query reached the backing "
                    f"for {tool}: {backing.calls}")
                assert all("sentinel" not in " ".join(batch)
                           for batch in backing.calls), backing.calls
        finally:
            teardown_errors: list[str] = []
            ms._hold_mcp_dispatch_after_request = real_hold
            ha_mcp_auth.await_under_wait_bound = real_await
            try:
                backing.release_first.set()
                for thread, label in ((request_thread, "request"),
                                      (blocker, "blocker")):
                    if thread is None:
                        continue
                    try:
                        if thread.is_alive():
                            thread.join(timeout=10.0)
                    except BaseException as exc:
                        teardown_errors.append(
                            f"the {label} thread join failed: {exc}")
                        continue
                    if thread.is_alive():
                        teardown_errors.append(
                            f"the {label} thread did not finish during teardown")
                if late["tasks"] and not late["done"].is_set():
                    late["done"].wait(timeout=10.0)
                try:
                    _drain_mcp_dispatch(ms, timeout=10.0)
                except BaseException as exc:
                    teardown_errors.append(f"dispatch drain failed: {exc}")
            finally:
                es.install_backing(None)
            assert not teardown_errors, teardown_errors

    q_queue, q_call = observed["queued"]
    r_queue, r_call = observed["running"]
    assert q_queue > 100.0 and q_call < 50.0, observed
    assert r_call > 100.0 and r_queue < 50.0, observed

    # Success control: the same MCP method with no hold answers normally, with
    # its JSON-RPC id intact and no private timing fields or breach warnings.
    caplog.clear()
    seen.clear()
    with caplog.at_level("WARNING"):
        body = _post_mcp_tool(tc, key, tool, arguments)
    assert body.get("id") == 1, body
    assert body["result"].get("isError") is not True, body
    rendered = json.dumps(body)
    assert "encode_timing" not in rendered
    assert "pre_handler_parts" not in rendered
    assert not [r for r in caplog.records
                if "transport wait bound" in r.getMessage()]
    assert not [ev for ev, _ in seen if ev == ha._TRANSPORT_WAIT_BOUND_EVENT]


def test_mcp_refused_search_modes_omit_only_themselves_and_explore_stays_live(
        authenticated_mcp, force_embedder_on, monkeypatch):
    """#16154: the recognized search tool's modes that submit a dense query
    (sessions, entry_points, issue_insight) each omit only their own pending
    input after a final inner timeout; the separately named explore tool still
    reaches its queued encode and runs.

    The short inner wait is TEST-LOCAL and starts only once the request's own
    input is observed pending behind the held blocking call, so cold or slow
    preparation cannot let the refusal fire before submission. The real wait
    still expires on its own deadline and publishes the real refusal."""
    import asyncio

    from tortoise import embed_seam as es
    from tortoise import monitoring

    tc, _org, key, ha, ms = authenticated_mcp
    inner_wait_s = 1.5
    setup_guard_s = 8.0
    outer_guard_s = 11.0
    request_join_s = 12.5
    warmup_wait_s = 26.0
    warmup_join_s = 30.0
    # The warmup is bounded separately with room for a cold preparation;
    # only the measured cases get the short inner bound.
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S",
                        warmup_wait_s)

    # Warm the explore path with a distinct unblocked request in the same
    # mounted fixture. It must actually encode and succeed; then the backing
    # is drained/detached and its observations are discarded.
    warmup_text = "warmup-explore-sentinel-16154"
    warmup_backing = _MCPGateBacking()
    warmup_backing.release_first.set()
    es.install_backing(warmup_backing)
    warmup_response: dict = {}
    warmup_thread = None
    try:
        def _warmup_request(_response=warmup_response) -> None:
            try:
                _response["body"] = _post_mcp_tool(
                    tc, key, "tortoise_explore",
                    {"node_id_or_query": warmup_text})
            except BaseException as exc:
                _response["error"] = exc

        warmup_thread = threading.Thread(target=_warmup_request, daemon=True)
        warmup_thread.start()
        warmup_thread.join(timeout=warmup_join_s)
        assert not warmup_thread.is_alive(), (
            f"the warmup explore did not finish within {warmup_join_s}s")
        assert "error" not in warmup_response, warmup_response
        warmup_body = warmup_response["body"]
        assert "error" not in warmup_body, warmup_body
        assert warmup_body.get("id") == 1, warmup_body
        assert warmup_body["result"].get("isError") is not True, warmup_body
        assert any(warmup_text in " ".join(batch)
                   for batch in warmup_backing.calls), (
            "the warmup explore did not actually encode its question")
        _drain_mcp_dispatch(ms)
    finally:
        warmup_backing.release_first.set()
        if warmup_thread is not None and warmup_thread.is_alive():
            warmup_thread.join(timeout=10.0)
        with contextlib.suppress(AssertionError):
            _drain_mcp_dispatch(ms, timeout=10.0)
        es.install_backing(None)
    warmup_backing = None
    warmup_response = None
    # Keep the read lane and embed fallback budgets above the inner refusal.
    # _ordered_wait starts the short wait once this query is actually queued.
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", outer_guard_s)

    cases = [
        ("tortoise_search",
         {"query": "sessions-mode-sentinel-16154", "mode": "sessions"},
         "sessions-mode-sentinel-16154", True),
        ("tortoise_search",
         {"query": "entry-points-sentinel-16154", "mode": "entry_points"},
         "entry-points-sentinel-16154", True),
        ("tortoise_search",
         {"title": "issue-mode-sentinel-16154", "mode": "issue_insight",
          "limit": 2},
         "issue-mode-sentinel-16154", True),
        ("tortoise_explore",
         {"node_id_or_query": "explore-live-sentinel-16154"},
         "explore-live-sentinel-16154", False),
    ]
    seen: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org_id, ev, props: seen.append((ev, dict(props))))
    probe_lock = threading.Lock()
    probe: dict = {"sentinel": None, "blocker_done": None,
                   "pending_seen": False, "error": None,
                   "outer_timed_out": False}
    ha_mcp_auth = ha._mcp_auth
    real_await = ha_mcp_auth.await_under_wait_bound

    async def _ordered_wait(task, timeout, *, reference, owner=None,
                            on_starved=None, budget_state=None):
        # The outer HTTP middleware passes on_starved/budget_state. Give it a
        # finite guard with room for the setup guard plus inner wait and reply
        # (all shorter than the blocker's fail-safe) so it cannot pre-empt the
        # inner refusal this test is checking; delegate every other argument.
        if on_starved is not None or budget_state is not None:
            try:
                return await real_await(
                    task, outer_guard_s, reference=reference, owner=owner,
                    on_starved=on_starved, budget_state=budget_state)
            except TimeoutError:
                with probe_lock:
                    probe["outer_timed_out"] = True
                raise
        with probe_lock:
            sentinel = probe["sentinel"]
            blocker_done = probe["blocker_done"]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + setup_guard_s
        pending_seen = False
        failure = None
        while loop.time() < deadline:
            if task.done():
                failure = (
                    "the dispatch completed before its input was observed pending")
                break
            if blocker_done is not None and blocker_done.is_set():
                failure = (
                    "the held blocker finished before the input was observed "
                    "pending")
                break
            collector = es._collector
            if collector is not None:
                # Brief synchronized queue observation; never held across an
                # await, and it yields to the event loop between checks.
                with collector._wakeup:
                    pending_seen = any(
                        sentinel in ticket.text for ticket in collector._queue)
            if pending_seen:
                break
            await asyncio.sleep(0.005)
        if not pending_seen and failure is None:
            failure = (
                "the request input never became pending behind the held call "
                "within the setup guard")
        with probe_lock:
            if pending_seen and probe["error"] is None:
                probe["pending_seen"] = True
            elif failure is not None and probe["error"] is None:
                probe["error"] = failure
        return await real_await(
            task, inner_wait_s, reference=reference, owner=owner,
            on_starved=on_starved, budget_state=budget_state)

    real_hold = ms._hold_mcp_dispatch_after_request
    late_holder: dict = {"late": None}

    def _observe_hold(task, *, _holder=late_holder, _real_hold=real_hold):
        late = _holder["late"]
        if late is not None:
            late["tasks"].append(task)

            def _completed(t, _late=late):
                _late["cancelled"] = t.cancelled()
                try:
                    _late["error"] = t.exception()
                except BaseException as exc:  # pragma: no cover
                    _late["error"] = exc
                finally:
                    _late["done"].set()

            task.add_done_callback(_completed)
        _real_hold(task)

    monkeypatch.setattr(ms, "_hold_mcp_dispatch_after_request", _observe_hold)
    monkeypatch.setattr(ha_mcp_auth, "await_under_wait_bound", _ordered_wait)
    try:
        for tool, arguments, sentinel, eligible in cases:
            backing = _MCPGateBacking()
            es.install_backing(backing)
            blocker_text = "mode-blocker-16154"
            blocker_state: dict = {}
            blocker_done = threading.Event()

            def _run_blocker(_state=blocker_state, _done=blocker_done,
                             _text=blocker_text) -> None:
                try:
                    _state["result"] = es.encode_query(_text)
                except BaseException as exc:
                    _state["error"] = exc
                finally:
                    _done.set()

            blocker = threading.Thread(target=_run_blocker, daemon=True)
            blocker_started = False
            late: dict = {"tasks": [], "done": threading.Event()}
            late_holder["late"] = late
            with probe_lock:
                probe["sentinel"] = sentinel
                probe["blocker_done"] = blocker_done
                probe["pending_seen"] = False
                probe["error"] = None
                probe["outer_timed_out"] = False
            response: dict = {}
            request_thread = None
            seen.clear()
            baseline_counts = monitoring.wait_bound_breach_counts()["total"]
            try:
                blocker.start()
                blocker_started = True
                assert backing.first_entered.wait(10.0), (
                    "the mode blocker never entered the backing")
                assert any(blocker_text in " ".join(batch)
                           for batch in backing.calls), (
                    f"the blocker input was not in service: {backing.calls}")
                assert not blocker_done.is_set(), (
                    "the blocker finished before the request started")

                def _request(_response=response, _tool=tool,
                             _arguments=arguments) -> None:
                    try:
                        _response["body"] = _post_mcp_tool(
                            tc, key, _tool, _arguments)
                    except BaseException as exc:
                        _response["error"] = exc

                request_thread = threading.Thread(target=_request, daemon=True)
                request_thread.start()
                request_thread.join(timeout=request_join_s)
                assert not request_thread.is_alive(), (
                    f"the {tool} request did not finish within "
                    f"{request_join_s}s")
                with probe_lock:
                    pending_seen = probe["pending_seen"]
                    probe_error = probe["error"]
                    outer_timed_out = probe["outer_timed_out"]
                assert outer_timed_out is False, (
                    f"the outer HTTP wait expired before the inner refusal "
                    f"for {tool} {arguments}")
                assert probe_error is None, (
                    f"{tool} {arguments} ordering failed: {probe_error}")
                assert pending_seen, (
                    f"{tool} {arguments} input {sentinel!r} was not observed "
                    "pending before the inner wait")
                assert "error" not in response, response
                body = response["body"]
                assert body.get("id") == 1, body
                assert body["result"]["isError"] is True, body
                assert "nextStep" not in body["result"]["structuredContent"]
                error = body["result"]["structuredContent"]["error"]
                assert error["code"] == -32009 == ha._mcp_auth.ERR_TIMEOUT, error
                data = error["data"]
                assert data.get("stage") == STAGE_EMBED_ENCODE, data
                breaches = _wait_breach(seen, ha, tool)
                assert len(breaches) == 1, (
                    f"expected one wait breach for {tool}, got {breaches}")
                assert (monitoring.wait_bound_breach_counts()["total"]
                        - baseline_counts == 1), (
                    f"expected one new wait breach for {tool}")
                assert len(late["tasks"]) == 1, late
                assert blocker.is_alive() and not blocker_done.is_set(), (
                    "the blocker was released before the refusal reply")
                assert not backing.later_call.is_set(), (
                    f"a queued input reached the backing while held: "
                    f"{backing.calls}")
                assert len(backing.calls) == 1, backing.calls

                backing.release_first.set()
                blocker.join(timeout=10.0)
                assert not blocker.is_alive(), (
                    "the blocker did not finish after release")
                assert "error" not in blocker_state, blocker_state
                assert blocker_state.get("result") is not None, blocker_state
                assert late["done"].wait(15.0), (
                    f"the abandoned {tool} {arguments} dispatch never completed")
                assert late.get("cancelled") is False, late
                assert late.get("error") is None, late
                _drain_mcp_dispatch(ms)
                calls = [" ".join(batch) for batch in backing.calls]
                assert any(blocker_text in text for text in calls), calls
                if eligible:
                    assert not backing.later_call.is_set(), (
                        f"refused {tool} {arguments} still reached the backing: "
                        f"{backing.calls}")
                    assert all(sentinel not in text for text in calls), (
                        backing.calls)
                else:
                    assert backing.later_call.wait(10.0), (
                        f"the separately named {tool} was suppressed: "
                        f"{backing.calls}")
                    assert any(sentinel in text for text in calls), (
                        backing.calls)
            finally:
                late_holder["late"] = None
                backing.release_first.set()
                if request_thread is not None and request_thread.is_alive():
                    request_thread.join(timeout=10.0)
                if blocker_started and blocker.is_alive():
                    blocker.join(timeout=10.0)
                if late["tasks"] and not late["done"].is_set():
                    late["done"].wait(timeout=10.0)
                with contextlib.suppress(AssertionError):
                    _drain_mcp_dispatch(ms, timeout=10.0)
                with probe_lock:
                    probe["sentinel"] = None
                    probe["blocker_done"] = None
                es.install_backing(None)
    finally:
        monkeypatch.setattr(ms, "_hold_mcp_dispatch_after_request", real_hold)
        monkeypatch.setattr(ha_mcp_auth, "await_under_wait_bound", real_await)


def test_safe_private_omission_does_not_record_an_error_or_fault(monkeypatch):
    """#16154 R4: _safe re-raises the private omission without recording a
    monitoring error or hosted fault; a live hosted exception and a live
    required-backing refusal each keep recording both as before."""
    from tortoise import hosted_errors
    from tortoise import mcp_server as ms
    from tortoise import query_refusal as qr
    from tortoise.exceptions import EmbedderUnavailableError

    recorded: list = []
    faults: list = []
    monkeypatch.setattr(ms.monitoring, "record_error",
                        lambda *a, **k: recorded.append((a, k)))
    monkeypatch.setattr(
        hosted_errors, "record_hosted_fault",
        lambda **kw: (faults.append(kw), "err_test_16154")[1])
    token = ms._transport_mode.set("http")
    org_token = ms._current_org_id.set("org-hosted-16154")
    try:
        with pytest.raises(qr.QueryOmitted):
            ms._safe(lambda: (_ for _ in ()).throw(qr.QueryOmitted()))
        assert recorded == [] and faults == [], (
            "a private omission recorded a hosted fault/error",
            recorded, faults)
        res = ms._safe(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert isinstance(res, ms._SafeError), res
        assert len(recorded) == 1, (
            "the live hosted-exception error recording was lost")
        assert len(faults) == 1 and faults[0]["surface"] == "mcp_tool_exception", (
            "the live hosted-exception fault recording was lost", faults)
        required = EmbedderUnavailableError(
            failure_kind="model_unavailable", model="test-model",
            context="test required backing")
        res2 = ms._safe(lambda: (_ for _ in ()).throw(required))
        assert isinstance(res2, ms._SafeError), res2
        assert len(recorded) == 2, (
            "the live required-backing error recording was lost")
        assert len(faults) == 2 and faults[1]["surface"] == "mcp_tool_exception", (
            "the live required-backing hosted-fault recording was lost", faults)
        assert faults[1]["org_id"] == "org-hosted-16154", faults[1]
    finally:
        ms._current_org_id.reset(org_token)
        ms._transport_mode.reset(token)


def test_mcp_explicit_graph_queued_refusal_omits_and_late_completes(
        authenticated_mcp, force_embedder_on, monkeypatch):
    """#16154 R1/R2: the explicit graph dispatch path (`_scoped_dispatch`)
    carries the eligible child signal too and omits a refused pending query."""
    import tortoise.embed_seam as es

    tc, _org, key, ha, ms = authenticated_mcp
    # Shorten only the inner wait. Shrinking the shared bound also shortens
    # the embed budget (#16684), letting keyword fallback win the race.
    real_await = ha._mcp_auth.await_under_wait_bound

    async def _short_inner_wait(task, timeout, **kwargs):
        if kwargs.get("on_starved") is None and kwargs.get("budget_state") is None:
            timeout = 1.5
        return await real_await(task, timeout, **kwargs)

    monkeypatch.setattr(ha._mcp_auth, "await_under_wait_bound", _short_inner_wait)
    backing = _MCPGateBacking()
    es.install_backing(backing)
    blocker = threading.Thread(
        target=lambda: es.encode_query("graph-blocker"), daemon=True)
    late: dict = {"done": threading.Event()}
    real_hold = ms._hold_mcp_dispatch_after_request

    def _observe_hold(task):
        def _completed(t):
            late["cancelled"] = t.cancelled()
            try:
                late["error"] = t.exception()
            except BaseException as exc:  # pragma: no cover
                late["error"] = exc
            finally:
                late["done"].set()

        task.add_done_callback(_completed)
        real_hold(task)

    monkeypatch.setattr(ms, "_hold_mcp_dispatch_after_request", _observe_hold)
    response: dict = {}
    try:
        blocker.start()
        assert backing.first_entered.wait(10.0)

        def _request():
            try:
                response["body"] = _post_mcp_tool(
                    tc, key, "tortoise_search",
                    {"query": "explicit-graph-sentinel-16154", "limit": 3,
                     "graph": "default"})
            except BaseException as exc:
                response["error"] = exc

        request_thread = threading.Thread(target=_request, daemon=True)
        request_thread.start()
        for _ in range(4000):
            collector = es._collector
            if collector is not None and len(collector._queue) >= 1:
                break
            threading.Event().wait(0.005)
        assert es._collector is not None and len(es._collector._queue) >= 1, (
            "the explicit-graph MCP query never queued behind the blocker")
        request_thread.join(timeout=15.0)
        assert not request_thread.is_alive()
        assert "error" not in response, response
        assert response["body"]["result"]["isError"] is True, response
        assert "nextStep" not in response["body"]["result"]["structuredContent"]
        backing.release_first.set()
        blocker.join(timeout=10.0)
        assert late["done"].wait(15.0), (
            "the abandoned explicit-graph MCP dispatch never completed")
        assert late.get("cancelled") is False and late.get("error") is None, late
        _drain_mcp_dispatch(ms)
        assert not backing.later_call.is_set(), backing.calls
        assert all("explicit-graph-sentinel-16154" not in " ".join(batch)
                   for batch in backing.calls), backing.calls
    finally:
        monkeypatch.setattr(ms, "_hold_mcp_dispatch_after_request", real_hold)
        backing.release_first.set()
        if blocker.is_alive():
            blocker.join(timeout=10.0)
        es.install_backing(None)


def test_mcp_two_organizations_identical_question_only_refused_org_omitted(
        authenticated_mcp, force_embedder_on, monkeypatch):
    """#16154 R2: two organizations send the identical question concurrently;
    refusing only org A suppresses org A's pending input while org B's live
    request still encodes and returns its own tenant's row."""
    import uuid

    import tortoise.embed_seam as es

    tc, _org_a, key_a, ha, ms = authenticated_mcp
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 3.0)
    reg = ha._make_sdk(namespace="registry")
    org_b = reg._org_create(f"other16154-{uuid.uuid4().hex[:8]}")
    key_b = reg._apikey_create(org_b["id"], "other-16154")["api_key"]
    sdk_b = ha._make_sdk(namespace=org_b["id"])
    marker = "B-marker-16154"
    sdk_b._create_point(
        "statement", f"shared-org-question-16154 {marker}",
        id=f"pt-{uuid.uuid4().hex[:10]}", status="live")
    question = "shared-org-question-16154"
    backing = _MCPGateBacking()
    es.install_backing(backing)
    import tortoise.search_engine as se_mod
    point_vector_calls: list = []
    real_run_vector = se_mod.run_vector_query

    def _spy_run_vector(graph, query_vec, *args, **kwargs):
        if kwargs.get("entity_type", "point") == "point":
            point_vector_calls.append(query_vec)
        return real_run_vector(graph, query_vec, *args, **kwargs)

    monkeypatch.setattr(se_mod, "run_vector_query", _spy_run_vector)
    blocker = threading.Thread(
        target=lambda: es.encode_query("org-blocker"), daemon=True)
    res_a: dict = {}
    res_b: dict = {}

    def _call(key, out):
        try:
            out["body"] = _post_mcp_tool(
                tc, key, "tortoise_search",
                {"query": question, "limit": 3})
        except BaseException as exc:
            out["error"] = exc

    thread_a = threading.Thread(target=_call, args=(key_a, res_a), daemon=True)
    thread_b = threading.Thread(target=_call, args=(key_b, res_b), daemon=True)
    try:
        blocker.start()
        assert backing.first_entered.wait(10.0)
        thread_a.start()
        for _ in range(4000):
            collector = es._collector
            if collector is not None and len(collector._queue) >= 1:
                break
            threading.Event().wait(0.005)
        assert es._collector is not None and len(es._collector._queue) >= 1
        # Start org B late enough that org A's deadline expires first while the
        # blocker is still held; org B then has time to run after release.
        time.sleep(2.2)
        thread_b.start()
        for _ in range(4000):
            collector = es._collector
            if collector is not None and len(collector._queue) >= 2:
                break
            threading.Event().wait(0.005)
        assert es._collector is not None and len(es._collector._queue) >= 2
        thread_a.join(timeout=15.0)
        assert not thread_a.is_alive()
        assert "error" not in res_a, res_a
        assert res_a["body"]["result"]["isError"] is True, res_a
        backing.release_first.set()
        blocker.join(timeout=10.0)
        thread_b.join(timeout=15.0)
        assert not thread_b.is_alive()
        assert "error" not in res_b, res_b
        body_b = res_b["body"]
        assert body_b["result"].get("isError") is not True, body_b
        assert marker in json.dumps(body_b), (
            f"org B's own live row was lost/misrouted: {body_b}")
        _drain_mcp_dispatch(ms)
        rendered_calls = [" ".join(batch) for batch in backing.calls]
        assert sum(question in text for text in rendered_calls) == 1, (
            f"the refused org A query also reached the backing: {backing.calls}")
        assert point_vector_calls and all(
            vec is not None for vec in point_vector_calls), (
            "org B's live point read did not run its dense leg with its own "
            f"vector: {point_vector_calls}")
    finally:
        backing.release_first.set()
        for thread in (blocker, thread_a, thread_b):
            if thread.is_alive():
                thread.join(timeout=10.0)
        es.install_backing(None)


@pytest.mark.asyncio
async def test_mcp_seam_without_transport_parent_keeps_stdio_unmarked(monkeypatch):
    """#16154 R1/R2: stdio/standalone MCP has no transport parent, so no child
    refusal signal is bound and a tool call stays ordinary/live."""
    from tortoise import mcp_server as ms
    from tortoise import query_refusal as qr

    seen: dict = {}

    async def _fake_call_tool(name, arguments=None, *, version=None,
                              run_middleware=True):
        seen["signal"] = qr.current_read_signal()
        seen["name"] = name
        return {"ok": "stdio-live"}

    monkeypatch.setattr(ms, "_original_call_tool", _fake_call_tool)
    monkeypatch.setattr(ms._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 10.0)
    result = await ms._await_under_mcp_wait_bound(
        "tortoise_search", {"query": "stdio-question"},
        version=None)
    assert result == {"ok": "stdio-live"}, result
    assert seen.get("name") == "tortoise_search"
    assert seen.get("signal") is None, (
        "stdio/standalone MCP bound an eligible refusal signal without a "
        "trusted hosted exchange")


def test_outer_http_refusal_reaches_waiting_mcp_search(
        tmp_path, force_embedder_on, monkeypatch):
    """#16154: a final outer HTTP 504 reaches a waiting authenticated MCP search.

    The app is mounted in FastMCP's one-response JSON mode so the transport
    has not started a response before dispatching: the outer
    ``WaitBoundMiddleware`` deadline is then the refusal that reaches the
    caller. Only the inner tool wait is given extra time, so the OUTER 504
    fires first while a real authenticated ``tortoise_search`` call
    sits queued behind a held batch. The test requires the eligible question
    to be observed pending BEFORE the 504, the 504 to carry the wait-bound
    JSON-RPC body with exactly one counted breach, the live batch and the
    abandoned handler to complete normally with no cancellation or unobserved
    exception, and the refused question never to reach the backing. The
    test-local JSON response setting is restored on both the passing path and
    a forced error, proved by comparing the FastMCP option before setup and
    after teardown in this same interpreter.
    """
    import fastmcp

    import tortoise.embed_seam as es
    from tortoise import monitoring

    option_before = fastmcp.settings.json_response

    sentinel = "outer-refusal-sentinel-16154"
    blocker_text = "outer-refusal-blocker-16154"
    (tmp_path / "main").mkdir()
    with _json_response_mounted_mcp(tmp_path / "main", monkeypatch) as (
            tc, org, key, ha, ms):
        assert fastmcp.settings.json_response is True
        assert ha._mcp_auth.ERR_TIMEOUT == -32009
        monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 2.5)

        # Deadline order only: the middleware passes on_starved/budget_state
        # and keeps the real bound; only the MCP tool seam gets extra time so
        # the OUTER refusal is the first final timeout.
        real_await = ha._mcp_auth.await_under_wait_bound

        async def _extended_inner_wait(task, timeout, *, reference,
                                       owner=None, on_starved=None,
                                       budget_state=None):
            if on_starved is None and budget_state is None:
                timeout = float(timeout) + 10.0
            return await real_await(
                task, timeout, reference=reference, owner=owner,
                on_starved=on_starved, budget_state=budget_state)

        monkeypatch.setattr(ha._mcp_auth, "await_under_wait_bound",
                            _extended_inner_wait)

        seen: list = []
        monkeypatch.setattr(
            ha, "_track_analytics_event",
            lambda org_id, ev, props: seen.append((ev, dict(props))))

        late: dict = {"tasks": [], "done": threading.Event()}
        real_track = ha._track_wait_bound_request

        def _observe_abandoned(task):
            late["tasks"].append(task)

            def _completed(t):
                late["cancelled"] = t.cancelled()
                try:
                    late["error"] = t.exception()
                except BaseException as exc:  # pragma: no cover
                    late["error"] = exc
                finally:
                    late["done"].set()

            task.add_done_callback(_completed)
            real_track(task)

        monkeypatch.setattr(ha, "_track_wait_bound_request",
                            _observe_abandoned)

        backing = _MCPGateBacking()
        es.install_backing(backing)
        blocker_state: dict = {}

        def _run_blocker():
            try:
                blocker_state["result"] = es.encode_query(blocker_text)
            except BaseException as exc:
                blocker_state["error"] = exc

        blocker = threading.Thread(target=_run_blocker, daemon=True)
        response: dict = {}
        request_thread = None
        baseline = monitoring.wait_bound_breach_counts()["total"]
        try:
            blocker.start()
            assert backing.first_entered.wait(10.0), (
                "the active encoder call never entered the held backing")

            # Negative control: an invalid key is rejected and never queues.
            bad = tc.post(
                "/mcp/",
                headers={**_MCP_TOOL_HEADERS,
                         "Authorization": "Bearer tt_invalid_16154"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "tortoise_search",
                                 "arguments": {
                                     "query": "bad-key-sentinel-16154",
                                     "limit": 3}}})
            assert bad.status_code == 401, bad.text
            collector = es._collector
            bad_pending = (collector is not None and any(
                "bad-key-sentinel-16154" in getattr(t, "text", "")
                for t in list(collector._queue)))
            assert not bad_pending, "a rejected key queued model work"
            assert monitoring.wait_bound_breach_counts()["total"] == baseline

            def _request():
                try:
                    response["r"] = tc.post(
                        "/mcp/",
                        headers={**_MCP_TOOL_HEADERS,
                                 "Authorization": f"Bearer {key}"},
                        json={"jsonrpc": "2.0", "id": 1,
                              "method": "tools/call",
                              "params": {
                                  "name": "tortoise_search",
                                  "arguments": {"query": sentinel,
                                                "limit": 3}}})
                except BaseException as exc:
                    response["error"] = exc

            request_thread = threading.Thread(target=_request, daemon=True)
            request_thread.start()

            # Positively witness THIS request's eligible input pending in the
            # collector BEFORE the outer deadline can answer the caller.
            pending = None
            for _ in range(4000):
                collector = es._collector
                if collector is not None:
                    pending = [t for t in list(collector._queue)
                               if sentinel in getattr(t, "text", "")]
                if pending:
                    break
                threading.Event().wait(0.005)
            assert pending, (
                "the eligible MCP search never queued a model input")
            assert request_thread.is_alive() and not response, (
                "the queued input was only seen after the outer refusal "
                "already returned")

            request_thread.join(timeout=15.0)
            assert not request_thread.is_alive()
            assert "error" not in response, response
            r = response["r"]
            assert r.status_code == 504, (
                f"expected the outer HTTP 504, got {r.status_code}: "
                f"{r.text[:300]}")
            body = r.json()
            assert body["error"]["code"] == ha._mcp_auth.ERR_TIMEOUT, body
            assert body["error"]["message"] == (
                ha._mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE), body
            assert r.headers.get("retry-after") == str(
                ha._mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S), r.headers
            assert sentinel not in r.text
            assert org["id"] not in r.text
            assert len(late["tasks"]) == 1, (
                f"expected one abandoned app task, got {late['tasks']}")
            assert monitoring.wait_bound_breach_counts()["total"] - baseline == 1
            assert len(backing.calls) == 1 and not backing.later_call.is_set(), (
                f"the still-held bundle called the backing: {backing.calls}")

            # Release the live work. The active call must finish normally...
            backing.release_first.set()
            blocker.join(timeout=10.0)
            assert not blocker.is_alive()
            assert "error" not in blocker_state, blocker_state
            assert blocker_state.get("result") is not None, blocker_state
            # ...and the abandoned handler must end normally, not cancelled
            # and with no unobserved exception.
            assert late["done"].wait(15.0), (
                "the abandoned handler never completed after the hold released")
            assert late.get("cancelled") is False, late
            assert late.get("error") is None, late
            _drain_mcp_dispatch(ms)

            # The refused question never entered a model batch.
            calls = [" ".join(batch) for batch in backing.calls]
            assert any(blocker_text in text for text in calls), calls
            assert all(sentinel not in text for text in calls), (
                f"the refused question reached the model batch: "
                f"{backing.calls}")
            assert len(backing.calls) == 1 and not backing.later_call.is_set(), (
                f"the omitted question reached the backing: {backing.calls}")

            deadline = time.monotonic() + 5.0
            events = [p for e, p in list(seen)
                      if e == ha._TRANSPORT_WAIT_BOUND_EVENT]
            while time.monotonic() < deadline and not events:
                time.sleep(0.01)
                events = [p for e, p in list(seen)
                          if e == ha._TRANSPORT_WAIT_BOUND_EVENT]
            assert len(events) == 1, events
            assert events[0].get("method") == "POST", events[0]
            assert events[0].get("path", "").startswith("/mcp"), events[0]
            assert set(events[0]) <= ha._ALLOWED_ANALYTICS_PROPS
            assert sentinel not in json.dumps(events[0])
            assert org["id"] not in json.dumps(events[0])
        finally:
            backing.release_first.set()
            if request_thread is not None and request_thread.is_alive():
                request_thread.join(timeout=10.0)
            if blocker.is_alive():
                blocker.join(timeout=10.0)
            es.install_backing(None)

    assert fastmcp.settings.json_response == option_before, (
        "the test-local JSON response mode leaked past the passing fixture")

    # Same interpreter, forced error: restoration must survive a raise inside
    # the mounted fixture as well.
    (tmp_path / "forced").mkdir()
    with (
        pytest.raises(RuntimeError, match="forced setup/response error"),
        _json_response_mounted_mcp(tmp_path / "forced", monkeypatch),
    ):
        assert fastmcp.settings.json_response is True
        raise RuntimeError("forced setup/response error")
    assert fastmcp.settings.json_response == option_before, (
        "the test-local JSON response mode leaked past a forced error")
