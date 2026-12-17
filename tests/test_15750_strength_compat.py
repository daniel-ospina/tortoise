"""The DEPRECATED `strength=` still answers on `adjust_relationship` — as a DAMPER.

WHY THIS FILE EXISTS. #14936 removed the free numeric `strength` from this door
and replaced it with the closed `magnitude`/`charge` pair (an owner decision, and
not reverted here). But this door is the one the onboarding document TEACHES, so
every caller written before that ruling was left passing a keyword the handler no
longer accepted — a `TypeError`, not a refusal. The keyword therefore answers
again, as a DEPRECATED alias with a deterministic mapping into the new vocabulary.

THE MAPPING IS THE PRE-#14936 MEANING, PRESERVED. `strength` was a NON-NEGATIVE
DAMPENING AMOUNT (`w_eff = w x (1 - strength)`, band [0.10, 0.50]), so the alias
maps it to `charge='decrease'` with the magnitude `weights.legacy_strength_grade`
gives the same number — the SAME rule a stored pre-#14936 row migrates by:

    charge    always 'decrease'                 (a legacy number = "less relevant")
    magnitude `legacy_strength_grade(strength)`:
                ≤ 0.293 → 'slight'      (ladder x0.80)
                ≤ 0.441 → 'moderate'    (x0.625)
                else    → 'strong'      (x0.50; `decisive` is unreachable —
                                         the legacy band caps at 0.50)

⛔ THE ROW THAT MATTERS MOST IS `test_the_alias_can_never_boost`: a compatibility
shim for a dampening parameter must not be a boost path. The mapping this file
replaced (`charge = 'increase' if value >= 0`) turned every value a legacy caller
could actually have sent into a BOOST — `strength=0.5`, which meant x0.50, wrote
x2.00 — silently, on the one door the compatibility shim exists for. Since no
pre-#14936 caller could send a negative number (the band is non-negative and the
SDK range-checked 0-1), a negative value is a NEW declaration and is refused with
`charge='increase'` named, rather than read as a boost.

The two thresholds are `weights.py`'s, not this door's: the migration and the
alias share them, and the last test binds the alias to the migration across the
whole band so the two cannot drift.

Named for the change tag it was written under; the review that produced this
semantics, and the whole rationale, are on PR #15740.

Runnable with:
    uv run python tools/test_lane.py run -- tests/test_15750_strength_compat.py -v
"""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import os

import pytest

# The transport context `_safe`/`_quota_gated` read (#236); mirrors
# `tests/test_11609_write_containers.py`.
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from tortoise import mcp_server
from tortoise.mcp_auth import (
    _current_org_id,
    _current_org_limits,
    _transport_mode,
)
from tortoise.weights import (
    MITIGATION_LEGACY_MODERATE_MAX,
    MITIGATION_LEGACY_SLIGHT_MAX,
    legacy_strength_grade,
    mitigation_multiplier,
)

SENTINEL = object()


@pytest.fixture(autouse=True)
def _transport_context():
    _transport_mode.set("stdio")
    _current_org_id.set(None)
    _current_org_limits.set(None)
    yield
    _transport_mode.set(None)
    _current_org_id.set(None)
    _current_org_limits.set(None)


class _Recorder:
    """Records the call the door makes, so the pair it RESOLVED is the assertion."""

    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return SENTINEL


def _stub_sdk(**methods):
    """A stand-in for the org SDK holding ONLY the named methods.

    Deliberately not a `Mock`: a Mock answers ANY attribute, so a door reaching a
    name this stub was not given would look like a successful delegation.
    """
    stub = type("_Stub", (), {})()
    for name, value in methods.items():
        setattr(stub, name, value)
    return stub


@pytest.fixture
def mitigate(monkeypatch):
    """The door wired to a recorder in place of `SDK._mitigate_operator`."""
    recorder = _Recorder()
    monkeypatch.setattr(mcp_server, "_get_org_sdk",
                        lambda: _stub_sdk(_mitigate_operator=recorder))
    return recorder


def _declared(recorder) -> tuple[str, str]:
    """The (charge, magnitude) pair the door declared, out of the recorded call."""
    assert len(recorder.calls) == 1, recorder.calls
    kwargs = recorder.calls[0][1]
    return kwargs.get("charge"), kwargs.get("magnitude")


# ── 1. (d) the parameter is ADVERTISED to callers ───────────────────────────
#
# The compat path is worthless if a caller cannot see it: `tools/list` publishes
# the inputSchema derived from the handler's signature, and an agent reads THAT.
# Both halves are asserted, because they are two different derives of the same
# declaration (the Python signature and the served schema).

def test_strength_is_in_the_handler_signature():
    params = inspect.signature(mcp_server.tortoise_adjust_relationship).parameters
    assert "strength" in params, sorted(params)
    assert params["strength"].default is None, params["strength"]
    # and the closed pair it aliases is untouched
    assert params["magnitude"].default is None
    assert params["charge"].default is None


def test_strength_is_in_the_served_input_schema():
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    spec = tools["tortoise_adjust_relationship"]
    properties = spec.parameters["properties"]
    assert "strength" in properties, sorted(properties)
    # nothing became required: this is a compatibility alias, not a new argument
    assert "strength" not in (spec.parameters.get("required") or []), spec.parameters
    # deliberately still a bare number (an alias for the pair, not a fifth choice);
    # pydantic renders an Optional[float] as `anyOf: [number, null]`, so both the
    # direct and the nullable spelling are accepted rather than pinning pydantic's
    # rendering of the day.
    declared_type = properties["strength"]
    if "type" in declared_type:
        assert declared_type["type"] in {"number", "null"}, declared_type
    else:
        assert {json.dumps(branch) for branch in declared_type.get("anyOf", [])} >= {
            json.dumps({"type": "number"}), json.dumps({"type": "null"})}, declared_type
    assert declared_type.get("default") is None, declared_type


# ── 2. (a) the legacy call succeeds and produces the DOCUMENTED pair ────────

def test_legacy_strength_0_5_is_half_the_influence(mitigate):
    """`strength=0.5` — "halve its influence" — is `decrease` x `strong` (x0.50).

    This is the row the review's P0 was about. Under `w_eff = w x (1 - strength)`
    a 0.5 meant exactly a halving, and the closed pair's `decrease` x `strong` IS
    x0.50 — so the legacy call keeps the meaning it had, and the alias is a
    compatibility path rather than a re-declaration.
    """
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy caller", strength=0.5)
    assert got is SENTINEL, got
    assert _declared(mitigate) == ("decrease", "strong"), mitigate.calls
    # the derived legacy projection is NOT forwarded: the raw number never leaves
    # this door, which is the whole point of resolving it here
    assert "strength" not in mitigate.calls[0][1], mitigate.calls
    assert mitigation_multiplier("decrease", "strong") == pytest.approx(0.50)


def test_a_legacy_call_reaches_storage_as_the_declared_pair(sdk_factory, monkeypatch):
    """END TO END: the mapped pair is what the GRAPH records, not just the kwarg.

    The recorder rows above prove the door resolves the alias; this one proves the
    resolved pair survives the write path (a regression that accepted
    `charge=`/`magnitude=` and stored neither would leave every other row green).

    It also pins the DIRECTION end to end: a POSITIVE strength DAMPENS, so the row
    must read back `decrease`. A revert to the sign-mapping the review rejected
    would write `increase` here and read back the weakest dampening (0.10) as the
    derived projection instead of the exact 0.50 — red on both counts.
    """
    sdk = sdk_factory(ensure_schema=True)
    src = sdk._create_point("statement", "T0 source", status="live", dedup=False)
    sdk._set_point_baseline(src["id"], 10, 1)
    claim = sdk._create_point("statement", "Downstream claim", status="live",
                              dedup=False)
    op = sdk._create_operator("IMPL", src["id"], [claim["id"]])
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)

    got = mcp_server.tortoise_adjust_relationship(
        op["id"], reason="legacy caller", strength=0.5)
    assert not isinstance(got, mcp_server._SafeError), got

    # ⛔ READ IT BACK THROUGH A SERVED DOOR, never `sdk._get_proj().g.query(...)`.
    # The row's claim is about what the GRAPH records, and a public read proves that
    # just as well — while a NEW untyped receiver is itself a red: this lane diff is
    # graded by `tools/sdk_privatise.py --check`, whose gate is the COUNT of untyped
    # receivers against the merge base's pinned total. The grandfathered
    # `_get_proj()` calls elsewhere in `tests/` sit inside that count; one added here
    # moves it 1441 -> 1442 (`sdk._get_proj().g.query`) and fails the required
    # `surface-guard` job for a reason that has nothing to do with the alias.
    stored = mcp_server.tortoise_get_point(got["id"])
    assert stored, stored
    charge = stored["mitigation_charge"]
    magnitude = stored["mitigation_magnitude"]
    strength = stored["mitigation_strength"]
    assert (charge, magnitude) == ("decrease", "strong"), stored
    # the derived projection of `decrease x strong` is EXACT (1 - 0.50 = 0.50),
    # and it is a FIXED POINT of `legacy_strength_grade` — so a strength-only
    # reader lands back on the same grade instead of a weaker one.
    assert float(strength) == pytest.approx(0.50), stored
    assert legacy_strength_grade(float(strength)) == "strong", stored


def test_the_legacy_POSITIONAL_slot_is_the_alias(mitigate):
    """The alias sits THIRD, its historical slot — a positional call still lands.

    Keyword calls are what the MCP wire sends, but a Python caller written before
    #14936 wrote `adjust_relationship(id, reason, strength)` positionally. Nothing
    else in this file can see that property: an insert before `strength` would keep
    every keyword row green and silently bend this call onto `magnitude`.
    """
    got = mcp_server.tortoise_adjust_relationship("op1", "why", 0.5)
    assert got is SENTINEL, got
    assert _declared(mitigate) == ("decrease", "strong"), mitigate.calls
    assert "strength" not in mitigate.calls[0][1], mitigate.calls


def test_a_legacy_FOURTH_positional_argument_is_refused_not_recorded(mitigate):
    """`(id, reason, strength, credibility)` — the old four-argument positional call.

    It cannot be honoured: the fourth slot belongs to `magnitude` now, so the old
    `credibility` string lands there and the two-spellings guard refuses the call.
    That is the LOUDEST available outcome, and the one this row exists to keep
    loud — the alternative (recording `"high"` as a magnitude, or the number as
    one) would write a declaration nobody made.
    """
    got = mcp_server.tortoise_adjust_relationship("op1", "why", 0.5, "high")
    assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, got
    assert "magnitude" in got["error"] and "strength" in got["error"], got
    assert mitigate.calls == [], mitigate.calls


def test_a_POST_14936_positional_call_is_REFUSED_not_bent_onto_the_alias(mitigate):
    """`(id, reason, "strong")` — a positional call written AFTER #14936.

    Slot 3 is `magnitude` on the merged tree, so this shape is legal there and
    binds `strength="strong"` once the alias occupies the historical slot. It is
    refused LOUDLY (a magnitude is not a number) rather than recorded, and the
    refusal says so — the trade this door made is that PRE-#14936 positionals
    keep working. Pinned because it is the one shape whose meaning the alias
    silently changes otherwise: without this row, `strength` could be moved out of
    slot 3 again and only a caller would notice.
    """
    got = mcp_server.tortoise_adjust_relationship("op1", "why", "strong")
    assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, got
    assert "must be a NUMBER" in got["error"], got
    assert mitigate.calls == [], mitigate.calls
    # …and the same call by KEYWORD is the supported spelling, which is the point
    mcp_server.tortoise_adjust_relationship("op1", "why", magnitude="strong")
    assert _declared(mitigate) == ("decrease", "strong"), mitigate.calls


# ── 3. (b) there is NO boost path, and a negative is refused ───────────────

def test_a_negative_strength_is_refused_and_names_the_closed_pair(mitigate):
    """A negative was never a legal legacy value, so it is not silently mapped.

    `strength` is a dampening amount (non-negative, [0.10, 0.50]) and the SDK
    range-checked 0-1, so `-0.2` is a NEW declaration — and a boost belongs on the
    closed pair rather than behind a number that reads as a dampening everywhere
    else. A refusal that does not say what to do instead gets retried verbatim,
    so it names `charge='increase'` and the magnitudes.
    """
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy caller", strength=-0.2)
    assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, got
    assert "NEGATIVE" in got["error"], got
    assert "charge='increase'" in got["error"], got
    assert mitigate.calls == [], mitigate.calls


def test_the_alias_can_never_boost(mitigate):
    """⛔ THE P0 FALSIFIER: no legal `strength` value may resolve to `increase`.

    The mapping this alias replaced read the SIGN, so every value a pre-#14936
    caller could really have sent (`0.10`–`0.50`) wrote a BOOST — `0.5` meaning
    "halve it" wrote x2.00, silently, through the one path the shim exists for.
    This sweeps the whole accepted domain, both ends included, and asserts the
    charge: a re-introduced sign rule reds here on the first positive value.
    """
    for strength in [*range(0, 1000, 7), 1000]:
        strength = strength / 1000
        mcp_server.tortoise_adjust_relationship(
            "op1", reason="no boost path", strength=strength)
        charge, magnitude = _declared(mitigate)
        assert charge == "decrease", (strength, charge, magnitude)
        mitigate.calls.clear()


# ── 4. (c) BOTH spellings in one call is REFUSED, with a typed error ────────

def test_strength_with_magnitude_is_refused(mitigate):
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="both", strength=0.5, magnitude="strong")
    assert isinstance(got, dict) and "error" in got, got
    assert got["code"] == mcp_server.ERR_INVALID, got
    assert "strength" in got["error"] and "magnitude" in got["error"], got
    assert mitigate.calls == [], mitigate.calls


def test_strength_with_charge_is_refused(mitigate):
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="both", strength=0.5, charge="decrease")
    assert got["code"] == mcp_server.ERR_INVALID, got
    assert mitigate.calls == [], mitigate.calls


def test_strength_with_both_pair_keys_is_refused_through_action_mitigate(monkeypatch):
    """The `action='mitigate'` spelling refuses it too — one guard, every arm."""
    shim = _Recorder()
    monkeypatch.setattr(mcp_server, "tortoise_operator_action", shim)
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="both", strength=0.5, magnitude="strong", action="mitigate")
    assert got["code"] == mcp_server.ERR_INVALID, got
    assert shim.calls == [], shim.calls


# ── 5. the band table itself, at every boundary ────────────────────────────

#: (strength, expected pair). Each boundary is asserted on BOTH sides, because a
#: one-sided table cannot tell a correct band from an off-by-one. The values
#: above the legacy band are the documented CLAMP, not a fourth band: the alias
#: preserves a stored-row migration that cannot reach `decisive`.
BAND_TABLE = [
    (0.0, ("decrease", "slight")),
    (0.1, ("decrease", "slight")),
    (MITIGATION_LEGACY_SLIGHT_MAX, ("decrease", "slight")),
    (MITIGATION_LEGACY_SLIGHT_MAX + 0.001, ("decrease", "moderate")),
    (MITIGATION_LEGACY_MODERATE_MAX, ("decrease", "moderate")),
    (MITIGATION_LEGACY_MODERATE_MAX + 0.001, ("decrease", "strong")),
    (0.5, ("decrease", "strong")),         # the top of the pre-#14936 band
    (0.9, ("decrease", "strong")),         # out of band → clamped, never decisive
    (1.0, ("decrease", "strong")),
]


@pytest.mark.parametrize("strength,expected", BAND_TABLE)
def test_the_band_table(strength, expected, mitigate):
    mcp_server.tortoise_adjust_relationship(
        "op1", reason="band table", strength=strength)
    assert _declared(mitigate) == expected, (strength, mitigate.calls)


def test_every_mappable_strength_lands_on_a_real_ladder_cell(mitigate):
    """No mapping may produce a hole: `mitigation_multiplier` must answer for all.

    The ladder has no `increase` x `decisive` cell, and one earlier revision of
    this alias could emit exactly that — so the property is swept over the whole
    accepted domain rather than spot-checked. The multiplier must also be a
    DAMPENING (`< 1.0`) at every point, which is the direction the parameter has.
    """
    for strength in [*range(0, 1000, 7), 1000]:
        strength = strength / 1000
        mcp_server.tortoise_adjust_relationship(
            "op1", reason="sweep", strength=strength)
        charge, magnitude = _declared(mitigate)
        assert charge == "decrease", (strength, charge, magnitude)
        assert mitigation_multiplier(charge, magnitude) < 1.0, (
            strength, charge, magnitude)
        mitigate.calls.clear()


# ── 6. values the alias REFUSES rather than coerces ────────────────────────

#: A negative (not a legacy reading at all), off-scale values, and unreadable
#: ones. All are refused rather than guessed at — the band CLAMP applies only
#: inside `[0, 1]`, and only to the magnitude (see `BAND_TABLE`), never to the
#: sign or to input that is not a number.
#: `10 ** 400` is the edge review cycle 5 found: a LEGAL `int` (and a legal JSON
#: number) whose magnitude `float()` cannot represent, so an unguarded conversion
#: raised `OverflowError` out of a door that promises a typed refusal.
REFUSALS = [
    (-0.2, "NEGATIVE"),
    (-1.0, "NEGATIVE"),
    (10 ** 400, "[0, 1]"),      # `float()` overflows — must still refuse, never raise
    (1.5, "[0, 1]"),            # out of the documented range
    (math.nan, "finite"),
    (math.inf, "finite"),
    ("0.5", "must be a NUMBER"),
    (True, "must be a NUMBER"),
]


@pytest.mark.parametrize("strength,needle", REFUSALS)
def test_unsupported_strength_is_refused_with_a_typed_error(
        strength, needle, mitigate):
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="refused", strength=strength)
    assert isinstance(got, dict) and "error" in got, (strength, got)
    assert got["code"] == mcp_server.ERR_INVALID, (strength, got)
    assert needle in got["error"], (strength, got["error"])
    assert mitigate.calls == [], (strength, mitigate.calls)


def test_an_int_past_the_digits_limit_is_refused_NOT_stringified():
    """The other half of the same class: 4300 is the REPR limit, not the float one.

    An `int` whose decimal expansion exceeds the interpreter's digit limit raises
    `ValueError` the moment it is stringified — so a refusal that echoed the value
    (or a `parametrize` table that let pytest build an id from it) explodes while
    REPORTING the refusal. The door decides the range on `bit_length()` for this
    reason, and the row asserts the message without ever converting the number.
    """
    huge = 10 ** 5000
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="huge", strength=huge)
    assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, (
        "a huge int must refuse with a typed error, never raise")
    assert "bits" in got["error"] and "[0, 1]" in got["error"], got["error"]


def test_a_huge_int_in_the_BOTH_spellings_shape_is_also_refused_not_stringified():
    """The same escape on the OTHER guard: the two-spellings check runs FIRST.

    The range guard decides on `bit_length()` so it never stringifies the value,
    but the both-spellings guard sits ABOVE it (it must, so no arm can invent a
    precedence) and it reports the values it received. Rendering a 5,000-digit
    `int` there raises `ValueError` while BUILDING the refusal — the door then
    escapes as a traceback instead of refusing, which is the class of defect the
    `strength=`-alone row above closes for the other guard. Both guards must
    therefore report a too-large number by type and bit length.
    """
    huge = 10 ** 5000
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="huge and both", strength=huge, magnitude="strong")
    assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, (
        "a huge int with a magnitude must refuse with a typed error, never raise")
    assert "bits" in got["error"], got["error"]


def test_a_subclass_whose_repr_RAISES_cannot_make_the_refusal_raise():
    """A refusal is a PRODUCT PROMISE: typed error, never a traceback.

    The row above closes this class for an over-large `int`; this one closes it for
    the branch the type gate ADMITS. `strength` is accepted as any `int`/`float`
    subclass, and a subclass may override `__repr__` to raise. The range guard then
    builds its message from that value, so before this fix the door raised
    `ValueError('repr boom')` out of `adjust_relationship` for each of the three
    out-of-range shapes below — the caller got a crash instead of `ERR_INVALID`.

    What is defended: "an out-of-range `strength` is REFUSED, tellably". What is
    NOT defended: the exact text inside the message (asserted only for the
    type-name token the helper emits), which is an incidental shape.
    """
    class EvilFloat(float):
        def __repr__(self):
            raise ValueError("repr boom")

    for value in (EvilFloat(1.5), EvilFloat(-0.5), EvilFloat(math.nan)):
        got = mcp_server.tortoise_adjust_relationship(
            "op1", reason="refused", strength=value)
        assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, (
            float.__repr__(value), got)
        # The helper reports the TYPE when it cannot render the value.
        assert "<EvilFloat>" in got["error"], (float.__repr__(value), got["error"])


def test_a_subclass_overriding_abs_or_float_cannot_raise_or_overflow(mitigate):
    """Subclass overrides of `__abs__`, `__float__`, or comparisons stay bounded."""
    class LyingInt(int):
        def __abs__(self):
            return 0

    class RaisingAbsCompareInt(int):
        def __abs__(self):
            class _BadCmp:
                def __gt__(self, other):
                    raise RuntimeError("cmp boom")

                def bit_length(self):
                    return 1
            return _BadCmp()

    class RaisingFloat(float):
        def __float__(self):
            raise RuntimeError("float boom")

    class NonFloatReturn(float):
        def __float__(self):
            return "not-a-float"

    class TrickyCompareFloat(float):
        def __float__(self):
            return self

        def __le__(self, other):
            raise RuntimeError("le boom")

    for bad in (LyingInt(10 ** 400), LyingInt(2), RaisingAbsCompareInt(10 ** 400),
                RaisingFloat(0.5), NonFloatReturn(0.5)):
        got = mcp_server.tortoise_adjust_relationship(
            "op1", reason="bad subclass", strength=bad)
        assert isinstance(got, dict) and got.get("code") == mcp_server.ERR_INVALID, got
        assert mitigate.calls == [], mitigate.calls

    mcp_server.tortoise_adjust_relationship(
        "op1", reason="subclass ok", strength=TrickyCompareFloat(0.25))
    assert _declared(mitigate) == ("decrease", "slight"), mitigate.calls


# ── 7. the compat path keeps the door's OTHER rules ────────────────────────

def test_strength_alone_still_requires_a_reason(mitigate):
    """Pre-#14936 behaviour, unchanged: a magnitude without a why is refused."""
    got = mcp_server.tortoise_adjust_relationship("op1", strength=0.3)
    assert got["code"] == mcp_server.ERR_INVALID, got
    assert "reason" in got["error"], got
    assert mitigate.calls == [], mitigate.calls


def test_strength_is_refused_on_the_annotate_arm(mitigate):
    """ONE arm per call — the alias belongs to the modulation arm."""
    dims = {"bias": 0.5, "precision": 0.5, "consistency": 0.5, "directness": 0.5}
    fields_only = mcp_server.tortoise_adjust_relationship(
        "op1", strength=0.2, **dims)
    assert fields_only["code"] == mcp_server.ERR_INVALID, fields_only
    assert "strength" in fields_only["error"], fields_only
    explicit = mcp_server.tortoise_adjust_relationship(
        "op1", strength=0.2, action="annotate", **dims)
    assert explicit["code"] == mcp_server.ERR_INVALID, explicit
    assert "strength" in explicit["error"], explicit
    assert mitigate.calls == [], mitigate.calls


def test_action_mitigate_forwards_the_RESOLVED_pair_not_the_raw_strength(monkeypatch):
    """The shim's own `strength` arm would store the number under its own rule.

    Forwarding the raw number would put the alias's meaning in a second place (the
    shim's), so the resolved pair is what travels.
    """
    shim = _Recorder()
    monkeypatch.setattr(mcp_server, "tortoise_operator_action", shim)
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy via action", strength=0.5, action="mitigate")
    assert got is SENTINEL, got
    assert len(shim.calls) == 1, shim.calls
    kwargs = shim.calls[0][1]
    assert (kwargs.get("charge"), kwargs.get("magnitude")) == ("decrease", "strong"), kwargs
    assert "strength" not in kwargs, kwargs


# ── 8. the alias IS the stored-row migration, across the whole band ────────

def test_the_alias_grades_exactly_as_the_stored_row_migration_does(mitigate):
    """Same number, same API, same grade — the property P0 was about.

    A caller-supplied legacy number and a stored pre-#14936 `mitigation_strength`
    are the same number. If the door grows a table of its own they drift, and the
    drift is invisible until the two disagree about a real row — so the alias is
    bound here to `legacy_strength_grade` across the whole legacy band AND at both
    shared thresholds and their neighbours, where an off-by-one would live.
    """
    points = [step / 1000 for step in range(0, 501, 5)]
    points += [MITIGATION_LEGACY_SLIGHT_MAX, MITIGATION_LEGACY_SLIGHT_MAX + 0.001,
               MITIGATION_LEGACY_MODERATE_MAX, MITIGATION_LEGACY_MODERATE_MAX + 0.001,
               0.5]
    for strength in points:
        mcp_server.tortoise_adjust_relationship(
            "op1", reason="migration parity", strength=strength)
        assert _declared(mitigate) == ("decrease", legacy_strength_grade(strength)), (
            strength, mitigate.calls)
        mitigate.calls.clear()


def test_the_shared_band_edges_are_derived_from_the_ladder():
    """Both thresholds are the geometric midpoints of adjacent `decrease` steps.

    A test that retyped 0.293/0.441 would be a second mapping in a second place,
    and the two would drift on the first ladder edit. Each assertion below
    recomputes the boundary from `MITIGATION_MODULATOR_LADDER` and compares it to
    the constant the SHIPPED code reads, so a ladder edit that leaves a hand-typed
    boundary behind reds here.

    ⛔ Deliberately NOT pinned: the numeric values themselves. `== 0.293` would be
    a tautology against a constant that IS that literal, and it would ALSO red an
    intentional, reviewed ladder change — the opposite of the property this row
    exists to protect.
    """
    from tortoise.weights import MITIGATION_MODULATOR_LADDER as ladder

    strong = ladder["strong"]["decrease"]
    moderate = ladder["moderate"]["decrease"]
    slight = ladder["slight"]["decrease"]
    assert round(1 - math.sqrt(moderate * strong), 3) == MITIGATION_LEGACY_MODERATE_MAX
    assert round(1 - math.sqrt(slight * moderate), 3) == MITIGATION_LEGACY_SLIGHT_MAX
    # ordered, so the two bands in `_strength_alias_to_modulator` are a partition
    # of the legacy band rather than a shuffle — and the band caps at `strong`,
    # which is what makes `decisive` unreachable through the alias.
    assert 0 < MITIGATION_LEGACY_SLIGHT_MAX < MITIGATION_LEGACY_MODERATE_MAX < 0.5
    assert legacy_strength_grade(0.5) == "strong"
