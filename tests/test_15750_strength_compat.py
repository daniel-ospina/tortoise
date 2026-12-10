"""#15750 — the DEPRECATED `strength=` still answers on `adjust_relationship`.

WHY THIS FILE EXISTS. #14936 removed the free numeric `strength` from this door
and replaced it with the closed `magnitude`/`charge` pair (an owner decision, and
not reverted here). But this door is the one the onboarding document TEACHES, so
every caller written before that ruling was left passing a keyword the handler no
longer accepted — a `TypeError`, not a refusal. AGENTS.md's surface rule protects
that contract, so `strength` is back as a DEPRECATED ALIAS with a deterministic
mapping into the new vocabulary.

WHAT IS PINNED, AND WHERE THE OTHER HALF LIVES. Every assertion below reads an
observable of the shipped door: the keyword pair it hands the SDK's
`_mitigate_operator`, or the typed refusal it returns — plus ONE end-to-end row
(`test_a_legacy_call_reaches_storage_as_the_declared_pair`) that drives an
embedded store and reads `mitigation_charge` / `mitigation_magnitude` back off the
written Point, so "the legacy call succeeds" is proven at the layer a caller
actually sees and not only at the kwarg-recording seam. The remaining
half-a-store cases are cheap on a RECORDER, which is why most rows use one: the
whole band table — nine boundaries, four bands, two signs — stays falsifiable
without Docker.

THE MAPPING (documented in the door's own docstring, restated here so a reader of
the test can check the numbers without opening the handler):

    charge    `strength >= 0` → 'increase';   `strength < 0` → 'decrease'
    magnitude from `abs(strength)` on four bands over [0, 1]:
                ≤ 0.293 → 'slight'      (ladder x1.25 up / x0.80 down)
                ≤ 0.441 → 'moderate'    (x1.60 up / x0.625 down)
                ≤ 0.776 → 'strong'      (x2.00 up / x0.50 down)
                ≤ 1.000 → 'decisive'    (x0.10 down; `increase` has NO cell)

The three boundaries are ONE rule — the geometric midpoint of the adjacent
`decrease` multipliers on the #2315 scale `s = 1 - factor` — and the first two are
the same numbers `tortoise.weights.legacy_strength_grade` already uses, which the
last test in this file binds so the alias and the stored-row migration cannot
drift apart at those two edges.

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
    MITIGATION_ALIAS_STRONG_MAX,
    MITIGATION_LEGACY_MODERATE_MAX,
    MITIGATION_LEGACY_SLIGHT_MAX,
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

def test_legacy_strength_0_7_maps_to_increase_strong(mitigate):
    """`strength=0.7` — the value the brief names — is `increase` x `strong`.

    0.7 is inside the third band (0.441 < 0.7 ≤ 0.776) and its sign is positive,
    so the declared cell is the ladder's x2.00.
    """
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy caller", strength=0.7)
    assert got is SENTINEL, got
    assert _declared(mitigate) == ("increase", "strong"), mitigate.calls
    # the derived legacy projection is NOT forwarded: the raw number never leaves
    # this door, which is the whole point of resolving it here
    assert "strength" not in mitigate.calls[0][1], mitigate.calls


def test_a_legacy_call_reaches_storage_as_the_declared_pair(sdk_factory, monkeypatch):
    """END TO END: the mapped pair is what the GRAPH records, not just the kwarg.

    The recorder rows above prove the door resolves the alias; this one proves the
    resolved pair survives the write path, which is the half a kwarg-recording stub
    cannot see (a regression that accepted `charge=`/`magnitude=` and stored
    neither would leave every other row green).

    It also pins the DIRECTION the brief chose: a POSITIVE strength is a boost, so
    the row must read back `increase` — the pre-#14936 reading of the same number
    was a dampening, and a silent revert to it would red here first.
    """
    sdk = sdk_factory(ensure_schema=True)
    src = sdk._create_point("statement", "T0 source", status="live", dedup=False)
    sdk._set_point_baseline(src["id"], 10, 1)
    claim = sdk._create_point("statement", "Downstream claim", status="live",
                              dedup=False)
    op = sdk._create_operator("IMPL", src["id"], [claim["id"]])
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)

    got = mcp_server.tortoise_adjust_relationship(
        op["id"], reason="legacy caller", strength=0.7)
    assert not isinstance(got, mcp_server._SafeError), got

    stored = sdk._get_proj().g.query(
        "MATCH (o:Point {id:$id})-[:mitigated_by]->(m:Point) "
        "RETURN m.mitigation_charge, m.mitigation_magnitude, m.mitigation_strength",
        params={"id": op["id"]}).result_set
    assert len(stored) == 1, stored
    charge, magnitude, strength = stored[0]
    assert (charge, magnitude) == ("increase", "strong"), stored
    # the derived legacy projection of a BOOST is the legacy band's WEAK end, never
    # a number a strength-only reader could mistake for a strong dampening
    assert float(strength) == pytest.approx(0.10), stored


def test_the_legacy_POSITIONAL_slot_is_the_alias(mitigate):
    """The alias sits THIRD, its historical slot — a positional call still lands.

    Keyword calls are what the MCP wire sends, but a Python caller written before
    #14936 wrote `adjust_relationship(id, reason, strength)` positionally. Nothing
    else in this file can see that property: an insert before `strength` would keep
    every keyword row green and silently bend this call onto `magnitude`.
    """
    got = mcp_server.tortoise_adjust_relationship("op1", "why", 0.7)
    assert got is SENTINEL, got
    assert _declared(mitigate) == ("increase", "strong"), mitigate.calls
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
    assert mitigate.calls == [], mitigate.calls


# ── 3. (b) a NEGATIVE strength is a decrease ────────────────────────────────

def test_negative_strength_maps_to_decrease(mitigate):
    mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy caller", strength=-0.2)
    assert _declared(mitigate) == ("decrease", "slight"), mitigate.calls


def test_negative_high_strength_reaches_the_decisive_cell(mitigate):
    """The `decisive` band is reachable on the DOWN side only — -0.9 → x0.10."""
    mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy caller", strength=-0.9)
    assert _declared(mitigate) == ("decrease", "decisive"), mitigate.calls
    assert mitigation_multiplier("decrease", "decisive") == pytest.approx(0.10)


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
        "op1", reason="both", strength=-0.5, charge="decrease")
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
#: one-sided table cannot tell a correct band from an off-by-one.
BAND_TABLE = [
    (0.0, ("increase", "slight")),      # the sign rule's >= 0 arm, no zero case
    (0.1, ("increase", "slight")),
    (MITIGATION_LEGACY_SLIGHT_MAX, ("increase", "slight")),
    (MITIGATION_LEGACY_SLIGHT_MAX + 0.001, ("increase", "moderate")),
    (MITIGATION_LEGACY_MODERATE_MAX, ("increase", "moderate")),
    (MITIGATION_LEGACY_MODERATE_MAX + 0.001, ("increase", "strong")),
    (0.776, ("increase", "strong")),
    (-0.1, ("decrease", "slight")),
    (-MITIGATION_LEGACY_SLIGHT_MAX, ("decrease", "slight")),
    (-MITIGATION_LEGACY_SLIGHT_MAX - 0.001, ("decrease", "moderate")),
    (-MITIGATION_LEGACY_MODERATE_MAX - 0.001, ("decrease", "strong")),
    (-0.776, ("decrease", "strong")),
    (-0.7761, ("decrease", "decisive")),
    (-1.0, ("decrease", "decisive")),
]


@pytest.mark.parametrize("strength,expected", BAND_TABLE)
def test_the_band_table(strength, expected, mitigate):
    mcp_server.tortoise_adjust_relationship(
        "op1", reason="band table", strength=strength)
    assert _declared(mitigate) == expected, (strength, mitigate.calls)


def test_every_mappable_strength_lands_on_a_real_ladder_cell(mitigate):
    """No mapping may produce a hole: `mitigation_multiplier` must answer for all.

    The ladder has no `increase` x `decisive` cell, so a mapping that emitted one
    would raise at the engine. Swept rather than spot-checked, because the hole is
    exactly one band wide. The sweep runs over the WHOLE mappable domain on both
    sides — `[-1, 0.776]` — and stops exactly at the boundary (10 steps per 0.001
    short of it), so the last step exercises the top of the `strong` band; the
    hole above it is asserted separately below, as a refusal.
    """
    top = MITIGATION_ALIAS_STRONG_MAX
    for step in range(-1000, int(top * 1000) + 1, 7):
        strength = step / 1000
        mcp_server.tortoise_adjust_relationship(
            "op1", reason="sweep", strength=strength)
        charge, magnitude = _declared(mitigate)
        assert charge in ("increase", "decrease"), (strength, charge)
        assert mitigation_multiplier(charge, magnitude) > 0, (strength, charge, magnitude)
        mitigate.calls.clear()


# ── 6. values the alias REFUSES rather than coerces ────────────────────────

#: `0.777` is the `increase` x `decisive` hole; the rest are off-scale or
#: unreadable. All are refused (a clamp would be a different declaration).
#: `10 ** 400` is the edge review cycle 5 found: a LEGAL `int` (and a legal JSON
#: number) whose magnitude `float()` cannot represent, so an unguarded conversion
#: raised `OverflowError` out of a door that promises a typed refusal.
REFUSALS = [
    (0.777, "decisive"),        # would need the missing increase x decisive cell
    (0.9, "decisive"),
    (1.0, "decisive"),
    (10 ** 400, "[-1, 1]"),     # `float()` cannot represent it
    (1.5, "[-1, 1]"),           # out of the documented range
    (-1.5, "[-1, 1]"),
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
    assert "bits" in got["error"] and "[-1, 1]" in got["error"], got["error"]


def test_the_increase_decisive_refusal_names_the_way_out(mitigate):
    """A refusal that does not say what to do instead gets retried verbatim.

    ⛔ AND it must not steer a legacy dampener into a BOOST (review cycle 2): the
    remedy this message used to give — "a strength at or below 0.776" — takes a
    caller who declared the STRONGEST dampening (`strength=0.9` under
    `w_eff = w x (1 - strength)`) and hands them `increase` x `strong` = x2.00, a
    20x swing with no error. The refusal therefore names the legacy reading FIRST
    and points at `charge='decrease'`.
    """
    error = mcp_server.tortoise_adjust_relationship(
        "op1", reason="hole", strength=0.9)["error"]
    assert "0.776" in error, error
    assert "charge='decrease'" in error and "DAMPENING" in error, error
    assert "BOOST, not a weaker dampening" in error, error


# ── 7. the compat path keeps the door's OTHER rules ────────────────────────

def test_strength_alone_still_requires_a_reason(mitigate):
    """Pre-#14936 behaviour, unchanged: a magnitude without a why is refused."""
    got = mcp_server.tortoise_adjust_relationship("op1", strength=-0.3)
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
    """The shim's own `strength` arm would store the legacy DOWN reading.

    Forwarding the number would write the opposite direction from the mapping this
    door documents, on one of the two spellings — so the resolved pair is what
    travels.
    """
    shim = _Recorder()
    monkeypatch.setattr(mcp_server, "tortoise_operator_action", shim)
    got = mcp_server.tortoise_adjust_relationship(
        "op1", reason="legacy via action", strength=0.7, action="mitigate")
    assert got is SENTINEL, got
    assert len(shim.calls) == 1, shim.calls
    kwargs = shim.calls[0][1]
    assert (kwargs.get("charge"), kwargs.get("magnitude")) == ("increase", "strong"), kwargs
    assert "strength" not in kwargs, kwargs


# ── 8. the alias and the stored-row migration agree at their shared edges ───

def test_the_shared_band_edges_are_the_stored_row_migration_s():
    """Every threshold is BOUND to the ladder — computed from it, never typed here.

    A door (or a test) that retyped 0.293/0.441/0.776 would be a second mapping in
    a second place, and the two would drift on the first ladder edit. Each
    assertion below recomputes the boundary from `MITIGATION_MODULATOR_LADDER`
    and compares it to the constant the SHIPPED CODE reads, so a ladder edit that
    leaves a hand-typed boundary behind reds here (and `weights.py`'s own comment
    promises exactly that: `decisive` 0.10 → 0.05 must move the alias's band).

    ⛔ Deliberately NOT pinned: the numeric values themselves. `== 0.776` (or a
    literal `(0.293, 0.441)` tuple) would be a tautology against a constant that IS
    that literal, and it would ALSO red an intentional, reviewed ladder change —
    the opposite of the property this row exists to protect.
    """
    from tortoise.weights import MITIGATION_MODULATOR_LADDER as ladder

    strong = ladder["strong"]["decrease"]
    moderate = ladder["moderate"]["decrease"]
    slight = ladder["slight"]["decrease"]
    decisive = ladder["decisive"]["decrease"]
    # each edge is the GEOMETRIC MIDPOINT of its two neighbours on the
    # s = 1 - factor scale — one rule, three edges, including the fourth band that
    # only a caller-supplied strength can reach.
    assert round(1 - math.sqrt(strong * decisive), 3) == MITIGATION_ALIAS_STRONG_MAX
    assert round(1 - math.sqrt(moderate * strong), 3) == MITIGATION_LEGACY_MODERATE_MAX
    assert round(1 - math.sqrt(slight * moderate), 3) == MITIGATION_LEGACY_SLIGHT_MAX
    # and the bands are ORDERED, which is what makes the ladder in
    # `_strength_alias_to_modulator` a partition of [0, 1] rather than a shuffle.
    assert 0 < MITIGATION_LEGACY_SLIGHT_MAX < MITIGATION_LEGACY_MODERATE_MAX \
        < MITIGATION_ALIAS_STRONG_MAX < 1
