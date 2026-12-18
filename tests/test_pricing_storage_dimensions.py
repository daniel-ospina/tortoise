"""#11758 — the two purchasable storage dimensions, per account, in the artifact.

This file pins the DECISION RECORD on #11758 (comment 7854858829, owner,
2026-12-18; overrides comment 6807826749) against the artifact, the loader
and the overage arithmetic:

    two purchasable dimensions per account, unlimited graphs —
    stored data $0.50/GB-month, hot capacity $100/GB-month

What it deliberately does NOT claim: that a free tenant is REFUSED at the
included amount. The refusal is `tortoise/allowance_gate.py`, and since
`#13084` the two storage dimensions are in DIFFERENT states there:
`postgres_storage` is BLOCKED (no per-org Postgres byte meter exists), while
`graph_storage` is ARMED at the tier's hot window (77/102/615 MB) and
hard-refuses a WRITE at 1.5x it. That refusal rests on a LOWER BOUND estimate,
not on this file's arithmetic, so a test here asserting a refusal would be
asserting a different module's rule. What IS pinned here is the *billing*
semantics the artifact and #4815 already state: a tier that is not
overage-eligible cannot be billed for overage, and every paid tier can — plus
the invariant that keeps the one arming seam the only seam.

Two properties of this file are load-bearing and easy to lose in a refactor:

1. **The dimension names are the DECLARED registry names** from
   ``tortoise.cost_dimensions``, and the allowance keys are
   ``allowance_gate.ALLOWANCE_KEYS``' own values — pinned below, so the
   artifact, the loader and the gate cannot drift into three spellings.
2. **The storage allowance keys are ABSENT from ``tier_limits()``.** The
   allowance gate arms on key PRESENCE, so leaking them into the dict every
   caller treats as "the org's limits" would arm two blocked dimensions and
   answer HTTP 500 on every gated write. That is pinned as an invariant, not
   left as a comment.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import pytest

import tortoise.pricing as pricing

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CANONICAL = _REPO_ROOT / "product" / "pricing.json"
_FIXTURE = _REPO_ROOT / "tests" / "e2e" / "hosted" / "fixtures" / "pricing-e2e.json"

#: Every artifact `tortoise.pricing.tier_limits` can be pointed at. The E2E
#: fixture is a served copy (``TORTOISE_PRICING_PATH``), so a required key that
#: only canonical declares makes ``tier_limits('e2e_small')`` raise inside the
#: E2E lane — a failure that would look like an E2E bug, not a pricing one.
_ARTIFACTS = {"product/pricing.json": _CANONICAL,
              "tests/e2e/hosted/fixtures/pricing-e2e.json": _FIXTURE}


@pytest.fixture(autouse=True)
def _fresh_pricing():
    pricing.reload()
    yield
    pricing.reload()


# ── the two dimensions exist, and are READ ───────────────────────────────────

class TestTheTwoDimensionsExist:
    def test_both_declared_dimensions_are_loadable(self):
        dims = pricing.storage_dimensions()
        assert set(dims) == {"postgres_storage", "graph_storage"}
        assert pricing.STORAGE_DIMENSIONS == ("postgres_storage", "graph_storage")

    def test_rates_are_the_decision_record_rates(self):
        """$0.50 stored, $100 hot — #11758 comment 7854858829 (owner, 2026-12-18)."""
        assert pricing.storage_overage_rate("postgres_storage") == pytest.approx(0.50)
        assert pricing.storage_overage_rate("graph_storage") == pytest.approx(100.0)

    def test_the_labels_are_the_customer_facing_words(self):
        dims = pricing.storage_dimensions()
        assert dims["postgres_storage"]["label"] == "stored data"
        assert dims["graph_storage"]["label"] == "hot capacity"

    def test_an_undeclared_dimension_is_a_loud_error(self):
        """A default rate would price a dimension nobody decided."""
        with pytest.raises(KeyError):
            pricing.storage_overage_rate("cold_capacity")
        from tortoise.metering import storage_overage_cost_usd
        with pytest.raises(KeyError):
            storage_overage_cost_usd("solo", "cold_capacity", 1)

    def test_a_negative_or_nan_rate_is_refused(self, tmp_path, monkeypatch):
        """The rate is INPUT from a hand-edited file, so it needs the same
        fail-closed guard as `used`/`included`.

        Measured before this: a rate of -85.0 produced **$-8.50** — a CREDIT
        line nobody decided — and NaN produced a NaN cost, and both came back
        looking like an ordinary result. 0 is deliberately ALLOWED ("overage is
        free" is a legitimate promotion); only negative and non-finite are
        refused.
        """
        from tortoise.metering import storage_overage_cost_usd

        for bad in (-85.0, float("nan"), float("inf")):
            data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
            data["billing"]["storage"]["dimensions"][
                "graph_storage"]["overage_price_usd_per_gb_month"] = bad
            mutated = tmp_path / f"bad-{abs(bad)}.json"
            mutated.write_text(json.dumps(data), encoding="utf-8")
            monkeypatch.setattr(pricing, "_PRICING_PATH", str(mutated))
            pricing.reload()
            with pytest.raises(ValueError, match="must be"):
                pricing.storage_overage_rate("graph_storage")
            with pytest.raises(ValueError):
                storage_overage_cost_usd("solo", "graph_storage", 177)

    def test_a_zero_rate_is_allowed(self, tmp_path, monkeypatch):
        """A zero rate is a legitimate configuration (overage is free during a
        promotion) — the guard must refuse a CREDIT, not a waiver.

        Mutation this REDs: tightening the bound from `>= 0` to `> 0`, which
        would refuse a valid artifact at import.
        """
        from tortoise.metering import storage_overage_cost_usd

        data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        data["billing"]["storage"]["dimensions"][
            "graph_storage"]["overage_price_usd_per_gb_month"] = 0.0
        mutated = tmp_path / "zero-rate.json"
        mutated.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(pricing, "_PRICING_PATH", str(mutated))
        pricing.reload()
        assert pricing.storage_overage_rate("graph_storage") == 0.0
        result = storage_overage_cost_usd("solo", "graph_storage", 177)
        assert result["overage_quantity"] == pytest.approx(100.0)
        assert result["overage_cost_usd"] == 0.0

    def test_the_rate_is_read_from_the_artifact_not_hardcoded(self, tmp_path,
                                                             monkeypatch):
        """Point the loader at a copy whose rate was changed: the reader must
        follow the artifact. This is the #5313 finding (a cost cell consumed by
        nothing is a no-op) applied to the new cell.

        ⚠️ ``_PRICING_PATH`` is resolved at IMPORT time (a module constant), so
        setting ``TORTOISE_PRICING_PATH`` mid-test changes nothing — the
        monkeypatch is on the constant, which is the only route that works
        (``tests/test_write_op_reachability.py`` documents the same trap).
        """
        data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        data["billing"]["storage"]["dimensions"][
            "postgres_storage"]["overage_price_usd_per_gb_month"] = 1.75
        mutated = tmp_path / "pricing.json"
        mutated.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(pricing, "_PRICING_PATH", str(mutated))
        pricing.reload()
        assert pricing.storage_overage_rate("postgres_storage") == \
            pytest.approx(1.75)


# ── the internal economics must not be able to come back ───────────────────

class TestTheInternalEconomicsStayOut:
    """⛔ THE ONE ASSERTION THAT MAKES THE `#15536` SPLIT UNDOABLE BY ACCIDENT.

    The owner moved the cost basis, the margin multiple, the comparables anchor
    and the `unit_trap` derivation out of this PUBLIC artifact, because they are
    internal business material (see `CONTRIBUTING.md`, "May this be committed to
    a public repo?"). Removing them without a guard leaves the split silent to
    undo: nothing reads those keys at runtime, so putting one back is green CI
    with no reader and no red — the change would survive until a human happened
    to read the diff.

    ⚠️ This asserts **absence**, which is the only thing a test can assert about
    a figure the artifact is forbidden to carry: it does not need to know what
    the value *was*, and it does not restate it. The invariant it protects has no
    number in it, so it cannot leak one.

    Mutation this REDs: re-adding any of these keys to the artifact or to the E2E
    fixture that mirrors it — the fixture included on purpose, because a fixture
    that keeps the figure is the same publication with an extra step.

    ⛔ **AND THERE IS DELIBERATELY NO SCANNER HERE FOR THE DERIVED FIGURES
    THEMSELVES** (`#15605` asked for one, and this class is the answer). Two
    reasons, either sufficient. (1) **A pattern for a removed figure re-publishes
    it**: the only way to assert that a specific number is absent is to name it in
    a public test file, which is the publication the rule forbids — computing it at
    import time from the vendor rates is the same disclosure with an extra step.
    (2) **A generic dollar-figure regex cannot tell a vendor's published overage
    rate from our cost basis**, so it would either pass the next real leak or
    block honest work until someone added an allow-list — which is exactly why
    `CONTRIBUTING.md` records that the gate is the QUESTION and that a scanner
    would be the wrong fix. Do not add one as a tidy-up.
    """

    FORBIDDEN = (
        "cost_basis_usd_per_gb_month",
        "margin_multiple",
        "market_anchor",
        "unit_trap",
        "falkordb_per_gb",
    )

    @pytest.mark.parametrize("path", [_CANONICAL, _FIXTURE],
                             ids=["artifact", "e2e-fixture"])
    def test_no_internal_economics_key_is_published(self, path):
        text = path.read_text(encoding="utf-8")
        found = [key for key in self.FORBIDDEN if f'"{key}"' in text]
        assert not found, (
            f"{path.relative_to(_REPO_ROOT)} publishes internal economics: "
            f"{found}. These belong in the private company repo "
            "(finance-accounting/model/pricing-cost-basis.md); see "
            "CONTRIBUTING.md, 'May this be committed to a public repo?' (#15536). "
            "A figure restated is a figure published.")

    def test_the_pointer_that_replaces_them_is_present(self):
        """The removal is only safe if it leaves a signpost where the figure
        would be re-added; an empty space reads as an oversight."""
        data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        note = data["billing"]["storage"].get("_internal_basis", "")
        assert "15536" in note and "pricing-cost-basis.md" in note, (
            "billing.storage._internal_basis must say where the internal "
            "economics went, or the next maintainer restores it "
            "(#15536)")


# ── the two meters' units, and the factor that carries real money ──────────

class TestTheUnitTrap:
    """⛔ THE COST-BASIS CASES THAT USED TO LIVE HERE ARE GONE BY DECISION.

    This class used to carry three assertions about our own economics on the hot
    dimension: our per-GB cost of DATA versus the per-PROVISIONED-GB figure it is
    derived from, the relation between the published rate and that basis, and the
    comparison against the market's effective per-GB-of-hot-data rate.

    ⛔ ALL THREE ARE REMOVED, AND NO FIGURE FROM THEM IS RESTATED HERE. The owner
    moved the cost basis, the margin multiple and the comparables anchor out of
    the public repo on `#15536` (they are internal business material), so
    `product/pricing.json` no longer carries the inputs those cases measured. A
    test cannot assert a number the artifact is forbidden to publish — and
    ⚠️ **writing the number into the paragraph that explains its removal is the
    SAME disclosure, in a place nothing later would think to check.** That is why
    this docstring names the *question* the removed cases asked and not the
    values they answered it with.

    ⚠️ The invariant they protected is NOT dropped, it MOVED: the rate-versus-
    basis relation and the comparison against the market's effective rate are
    recorded WITH the figures they constrain, in the private repo's
    `finance-accounting/model/pricing-cost-basis.md` — which is where to re-check
    them when either moves. What stays here is what a published artifact can
    still be wrong about: the unit conversion in the case below.
    """

    def test_hot_capacity_overage_is_priced_through_the_MB_factor(self):
        """⛔ THE DIMENSION WHOSE UNIT FACTOR CARRIES REAL MONEY.

        `graph_storage` is denominated in DECIMAL MB, so its overage crosses a
        factor of 1,000 before the $100/GB rate applies. Every other arithmetic
        test in this file uses `postgres_storage`, whose factor is 1 — so
        without this case the MB→GB conversion could be wrong by 10^3–10^6 with
        the whole suite green (measured: changing `_bytes_per_unit('MB')` to
        `return 1`, and separately to `BYTES_PER_GB // 1024`, both left the
        suite green).

        177 MB used against solo's 77 MB included = 100 MB over = 0.1 GB
        at $100/GB-month = $10.00.
        """
        from tortoise.metering import storage_overage_cost_usd

        over = storage_overage_cost_usd("solo", "graph_storage", 177)
        assert over["overage_quantity"] == pytest.approx(100.0)
        assert over["overage_gb"] == pytest.approx(0.1)
        assert over["overage_cost_usd"] == pytest.approx(10.00)

        # A full GB of hot capacity over the allowance is the rate itself — the
        # anchor that no factor error can survive.
        one_gb_over = storage_overage_cost_usd("solo", "graph_storage", 77 + 1000)
        assert one_gb_over["overage_gb"] == pytest.approx(1.0)
        assert one_gb_over["overage_cost_usd"] == pytest.approx(100.0)

        # And under the allowance nothing is owed.
        under = storage_overage_cost_usd("solo", "graph_storage", 10)
        assert under["overage_quantity"] == 0.0
        assert under["overage_cost_usd"] == 0.0

    def test_gb_is_decimal_and_pinned_once(self):
        """Two meters, two units (bytes, decimal MB) — one GB definition.

        A MiB/decimal mix is the measured 3.59x error class in
        docs/architecture/STORAGE-ARCHITECTURE.md, so the conversion lives in
        exactly one constant and the artifact restates it NUMERICALLY.

        ⛔ The artifact side is asserted by VALUE, not by grepping the prose for
        a substring: a disjunction over prose passes on a sentence that
        CONTRADICTS the constant (e.g. "1 GB = 1,073,741,824 bytes (1000 MiB)"
        contains "1000"), which would leave the one property this pair exists to
        protect unpinned.
        """
        assert pricing.BYTES_PER_GB == 1_000_000_000
        storage = json.loads(_CANONICAL.read_text(encoding="utf-8"))[
            "billing"]["storage"]
        assert storage["bytes_per_gb"] == pricing.BYTES_PER_GB, (
            "the artifact's bytes_per_gb and pricing.BYTES_PER_GB have diverged "
            "— one of the two changed without the other")
        assert "1,000 decimal MB" in storage["gb_definition"]

    def test_each_dimensions_unit_is_the_one_its_meter_publishes(self):
        """`postgres_storage` is bytes (#5331's ruled base); `graph_storage` is
        MB because that is what GRAPH.MEMORY USAGE publishes. Converting either
        at the artifact would force a presentation factor into a rate.

        ⛔ AND IT MUST BE THE **DECLARED** UNIT, not a fourth spelling. The
        allowance gate derives its own unit from `cost_dimensions` and states
        the rule outright: *"The unit of every entry is READ from the declared
        row … never restated here — two copies of a unit is how a unit factor
        goes wrong."* Without this leg, a re-denomination in `cost_dimensions`
        moves the gate's unit while the artifact (and `metering._bytes_per_unit`
        literal list) keep the old one, and nothing reds.
        """
        from tortoise.cost_dimensions import by_name

        dims = pricing.storage_dimensions()
        assert dims["postgres_storage"]["unit"] == "bytes"
        assert dims["graph_storage"]["unit"] == "MB"
        for name in pricing.STORAGE_DIMENSIONS:
            declared = str(by_name(name).unit).split()[0]
            assert dims[name]["unit"] == declared, (
                f"{name}: artifact unit {dims[name]['unit']!r} != the declared "
                f"cost_dimensions unit {declared!r} — the artifact may not be "
                f"a third copy of a unit")


# ── ONE registry: the artifact's keys ARE the gate's keys ───────────────────

def test_allowance_keys_are_the_allowance_gate_keys():
    """The artifact, the loader and the gate must not drift into three
    spellings. `allowance_gate.ALLOWANCE_KEYS` is the ONE declaration; the
    artifact's `allowance_key` must equal it for both storage dimensions.

    A runtime import of `allowance_gate` in `pricing.py` is avoided for IMPORT
    WEIGHT, not because a cycle makes it impossible: `quota` imports `pricing`
    only inside function bodies, so the import would in fact resolve. It is not
    taken because `allowance_gate` pulls in `quota`, and `pricing` is imported by
    tools, graph scripts and the `pricing-artifact` CI parity check, which must
    stay dependency-light. This pin therefore lives here, where importing both is
    safe and cheap.
    """
    from tortoise.allowance_gate import ALLOWANCE_KEYS

    dims = pricing.storage_dimensions()
    for name in pricing.STORAGE_DIMENSIONS:
        assert dims[name]["allowance_key"] == ALLOWANCE_KEYS[name], (
            f"{name}: artifact allowance_key {dims[name]['allowance_key']!r} != "
            f"allowance_gate.ALLOWANCE_KEYS {ALLOWANCE_KEYS[name]!r}")

    # …and the loader exposes the value under that SAME key.
    assert set(pricing.storage_limits("solo")) == {
        ALLOWANCE_KEYS[n] for n in pricing.STORAGE_DIMENSIONS}


def test_the_dimension_names_are_the_declared_cost_dimensions():
    from tortoise.cost_dimensions import by_name

    for name in pricing.STORAGE_DIMENSIONS:
        declared = by_name(name)  # raises KeyError when undeclared
        assert declared.name == name


# ── per ACCOUNT: nothing per graph, nothing per node ───────────────────────

class TestPerAccountNotPerGraph:
    def test_the_allowance_is_one_value_per_tier(self):
        """The artifact carries the allowance on the TIER, not on a graph — so
        there is nothing to multiply by the graph count."""
        data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        for tier, spec in data["tiers"].items():
            for name in pricing.STORAGE_DIMENSIONS:
                key = pricing.storage_dimensions()[name]["allowance_key"]
                assert key in spec, f"tier {tier!r} publishes no {key}"
                assert not isinstance(spec[key], (dict, list)), (
                    f"tier {tier!r} {key} is a collection — the allowance is "
                    f"PER ACCOUNT, so a per-graph split here would be the "
                    f"second-allowance layer the owner dropped (#6805077325)")

    def test_no_key_in_the_artifact_is_a_per_graph_or_per_node_price(self):
        """⛔ Nodes were retired as the customer-facing pricing unit
        (#4495/#5331) and the owner's correction on #11758 (6805077325) is
        "per account only". A new key that prices per graph or per node would
        be that decision reversed by a field name.

        `max_graph_nodes` is EXCLUDED because it is the documented legacy
        column that stays until the byte design replaces it — it is not a price
        and nothing here extends it.
        """
        data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        storage = data["billing"]["storage"]

        def _walk(node, path=""):
            if isinstance(node, dict):
                for k, v in node.items():
                    yield from _walk(v, f"{path}.{k}" if path else k)
            else:
                yield path, node

        for path, _value in _walk(storage):
            leaf = path.rsplit(".", 1)[-1]
            assert not leaf.startswith("per_graph"), (
                f"{path} prices per graph — the shape is per account")
            assert not leaf.startswith("per_node"), (
                f"{path} prices per node — nodes are not a pricing unit")
        # And the two scales are explicitly present, so the block cannot be
        # emptied to make this pass.
        assert set(storage["dimensions"]) == set(pricing.STORAGE_DIMENSIONS)

    def test_a_second_graph_does_not_double_the_allowance(self):
        """The accounting statement of "per account": the allowance is resolved
        from the TIER alone, so asking twice (two graphs) gives one allowance,
        and an account total is compared against ONE included figure — not N.

        Mutation this REDs: making `storage_limits` take a graph count, or
        multiplying the allowance by anything derived from the org's graphs.
        """
        first = pricing.storage_limits("solo")
        second = pricing.storage_limits("solo")
        assert first == second
        total_over_two_graphs = sum(
            [3_000_000_000, 3_000_000_000])  # account total, not per-graph
        from tortoise.metering import storage_overage_cost_usd
        result = storage_overage_cost_usd("solo", "postgres_storage",
                                          total_over_two_graphs)
        # 6 GB against ONE 1 GB allowance = 5 GB over, at $0.50 — not 2 x 5 GB.
        assert result["overage_gb"] == pytest.approx(5.0)
        assert result["overage_cost_usd"] == pytest.approx(2.50)


# ── free refuses / paid bills — the BILLING semantics ──────────────────────

class TestFreeCannotPurchasePaidCan:
    def test_only_paid_tiers_can_be_billed_for_storage_overage(self):
        """#4815 + the decision record's point 4.

        ⛔ THE RECORD SAYS *"Free / anon refuse at the included amount; paid
        tiers are never refused — bill and continue."* The REFUSAL half is
        BLOCKED, not absent: it is the allowance gate, and both storage
        dimensions are blocked there on instrument defects (see the module
        docstring). What this test pins is the OTHER half — the BILLING one:
        free/anon cannot be billed for storage overage, while every paid tier
        bills and continues.
        """
        from tortoise.metering import storage_overage_cost_usd

        big = 50_000_000_000  # 50 GB — far over every included amount, INCLUDING
        # team's 7.8 GB record allowance (using 5 GB there would be UNDER the
        # allowance and make this test assert a fiction for that tier)
        for tier in ("free", "anon"):
            result = storage_overage_cost_usd(tier, "postgres_storage", big)
            assert result["overage_purchasable"] is False, (
                f"{tier} must not be billable for storage overage")
            assert result["overage_cost_usd"] == 0.0
        for tier in ("solo", "pro", "team"):
            result = storage_overage_cost_usd(tier, "postgres_storage", big)
            assert result["overage_purchasable"] is True, (
                f"{tier} is a paid tier — it bills and continues (#4815)")
            assert result["overage_cost_usd"] > 0.0

    def test_the_free_record_allowance_is_unconfigured_not_a_measured_zero(self):
        """`free`/`anon` publish `null` for the record allowance because the
        owner gave "small" and no NUMBER (#11758 comment 6807281064). The
        arithmetic must say UNCONFIGURED rather than report a fabricated 0 as
        if it had measured an allowance.

        ⛔ If this starts failing because someone set a number, that number has
        to come from the owner — it is not derivable from the rates, and the
        decision record says so.
        """
        from tortoise.metering import storage_overage_cost_usd

        for tier in ("free", "anon"):
            result = storage_overage_cost_usd(tier, "postgres_storage", 1)
            assert result["included"] is None
            assert result["allowance_configured"] is False
            assert result["overage_quantity"] == 0.0
        for tier in ("solo", "pro", "team"):
            result = storage_overage_cost_usd(tier, "postgres_storage", 1)
            assert result["allowance_configured"] is True

    def test_free_and_anon_publish_zero_hot_capacity(self):
        """The decision record states free/anon's included hot capacity as 0 —
        this one IS a number the owner gave, so it is pinned."""
        for tier in ("free", "anon"):
            assert pricing.storage_limits(tier)["max_graph_storage_mb"] == 0


# ── the included amounts: derived from §8, and MARKED unconfirmed ──────────

class TestIncludedAmounts:
    def test_included_amounts_match_the_section_8_derivation(self):
        """`docs/architecture/SEARCH-ARCHITECTURE.md` §8: the 30%-of-price rule
        yields a ~77 MB hot window and ~1 GB record at solo; pro ≈102 MB / 1.3
        GB, team ≈615 MB / 7.8 GB.

        ⚠️ Those are DERIVED defaults, not owner-confirmed prices — see
        `_included_amounts_status`. This test pins the derivation, and the test
        below pins that the artifact SAYS it is unconfirmed.
        """
        expected = {
            "solo": (77, 1_000_000_000),
            "pro": (102, 1_300_000_000),
            "team": (615, 7_800_000_000),
        }
        for tier, (hot_mb, record_bytes) in expected.items():
            limits = pricing.storage_limits(tier)
            assert limits["max_graph_storage_mb"] == hot_mb, tier
            assert limits["max_postgres_storage_bytes"] == record_bytes, tier

    def test_the_included_amounts_are_marked_unconfirmed_in_the_artifact(self):
        """The decision record lists the included amounts as explicitly NOT
        decided ("a product choice, not implied by the rates"). The artifact
        must not present them as settled."""
        status = json.loads(_CANONICAL.read_text(encoding="utf-8"))[
            "billing"]["storage"]["_included_amounts_status"]
        assert "NOT OWNER-CONFIRMED" in status
        assert "DERIVED" in status
        # And it names the derivation, so a reader can re-check the figure.
        assert "SEARCH-ARCHITECTURE" in status

    def test_storage_allowances_scale_with_the_price(self):
        """The SHAPE of the included record allowances: strictly increasing with
        the tier price, and distinct per paid tier.

        §8 of `docs/architecture/SEARCH-ARCHITECTURE.md` derives them from a
        30%-of-price budget, and the reason they are *"a rounding choice"*
        rather than what binds a tenant is a ratio between that budget and our
        per-GB COST — a figure the owner moved out of this repo (`#15536`,
        internal business material; it now lives in the private repo's
        `finance-accounting/model/pricing-cost-basis.md`). ⛔ So the cost ratio
        is NOT asserted here any more: a test cannot measure a number the
        published artifact is forbidden to carry.

        ⚠️ What this case asserts is exactly, and only, what its body checks —
        monotonicity and distinctness. It does NOT assert that the allowance is
        "not what binds"; that is a money judgement against the cost basis above
        and it lives with the figures, in the private repo. Naming it here would
        be worse than dropping it, because a reader would take the name as cover
        for an invariant nothing pins. The exact bytes are pinned above.
        """
        paid = [t for t in pricing.all_tiers() if pricing.tier_price(t) > 0]
        by_price = sorted(paid, key=pricing.tier_price)
        allowances = [pricing.storage_limits(t)["max_postgres_storage_bytes"]
                      for t in by_price]
        assert allowances == sorted(allowances)
        assert len(set(allowances)) == len(allowances), (
            "two paid tiers share an included record allowance — the 30% rule "
            "gives each tier its own budget")


# ── the loader's fail-closed contract, and the anti-arming invariant ───────

class TestTheLoaderContract:
    def test_every_artifact_declares_the_storage_keys_on_every_tier(self):
        """`_REQUIRED_LIMIT_KEYS` gained both keys deliberately: a tier that
        publishes no storage allowance must fail LOUDLY, not read as "unlimited
        storage, free". The E2E fixture is a SERVED copy, so it must declare
        them too or `tier_limits('e2e_small')` raises inside the E2E lane.
        """
        canonical = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        for name, path in _ARTIFACTS.items():
            data = json.loads(path.read_text(encoding="utf-8"))
            for tier, spec in data["tiers"].items():
                for key in ("max_postgres_storage_bytes",
                            "max_graph_storage_mb"):
                    assert key in spec, (
                        f"{name}: tier {tier!r} is missing {key} — a MISSING "
                        f"key is exactly the drift _REQUIRED_LIMIT_KEYS exists "
                        f"to catch")
            # `null` is a legitimate value; a MISSING key is not. For every tier
            # the two artifacts SHARE, they must agree on the value.
            for tier in set(data["tiers"]) & set(canonical["tiers"]):
                for key in ("max_postgres_storage_bytes",
                            "max_graph_storage_mb"):
                    assert data["tiers"][tier][key] == \
                        canonical["tiers"][tier][key], (
                            f"{name}: tier {tier!r} {key} "
                            f"{data['tiers'][tier][key]!r} != canonical "
                            f"{canonical['tiers'][tier][key]!r}")

    def test_a_tier_missing_a_storage_key_fails_closed(self, tmp_path,
                                                      monkeypatch):
        """A tier that publishes no storage allowance must fail LOUDLY on BOTH
        readers, not read as "unlimited storage, free".

        ⛔ `storage_limits()` is the one the MONEY reads, and an absent key
        there reads as UNCONFIGURED = unlimited, so `storage_overage_cost_usd`
        would report `$0.00` for unbounded hot capacity while every check stayed
        green. Pinned separately from `tier_limits()` because they are separate
        scans — the first version of this file only pinned `tier_limits()` and
        the fail-open survived.

        Mutations this REDs: dropping either storage key from
        `_REQUIRED_LIMIT_KEYS`; reverting `storage_limits` to a bare `t.get()`.
        """
        data = json.loads(_CANONICAL.read_text(encoding="utf-8"))
        del data["tiers"]["solo"]["max_graph_storage_mb"]
        mutated = tmp_path / "pricing.json"
        mutated.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(pricing, "_PRICING_PATH", str(mutated))
        pricing.reload()
        with pytest.raises(KeyError, match="max_graph_storage_mb"):
            pricing.tier_limits("solo")
        with pytest.raises(KeyError, match="max_graph_storage_mb"):
            pricing.storage_limits("solo")
        from tortoise.metering import storage_overage_cost_usd
        with pytest.raises(KeyError, match="max_graph_storage_mb"):
            storage_overage_cost_usd("solo", "graph_storage", 10_000_000)

    def test_an_explicit_null_still_passes_the_fail_closed_scan(self):
        """`null` is the RECORDED free/anon state, not drift — only an ABSENT
        key may raise. A check that refused `null` would refuse the decision."""
        assert pricing.storage_limits("free") == {
            "max_postgres_storage_bytes": None, "max_graph_storage_mb": 0}

    def test_the_storage_keys_are_NOT_in_tier_limits(self):
        """⛔ THE ANTI-SECOND-SEAM INVARIANT. `allowance_gate.enforce_allowances`
        arms on key PRESENCE (`if dim.limit_key not in limits: continue`), so
        ANY limits dict that carries a storage key arms that dimension. The
        `tier_limits()` dict is what callers hand around as "the org's limits",
        so a storage key in it would arm `graph_storage` on a path that never
        passed `quota._arm_graph_storage` — the ONE seam `#13084` built, which
        carries the tier number from the artifact AND the estimate rule with it —
        and would arm `postgres_storage`, still BLOCKED for want of a per-org
        byte meter, answering HTTP 500 on every gated write.

        Mutation this REDs: moving either storage key into `tier_limits()`'s
        return dict "for symmetry" with the other limits.
        """
        from tortoise.allowance_gate import ALLOWANCE_KEYS

        storage_keys = {ALLOWANCE_KEYS[n] for n in pricing.STORAGE_DIMENSIONS}
        for tier in pricing.all_tiers():
            leaks = storage_keys & set(pricing.tier_limits(tier))
            assert not leaks, (
                f"tier_limits({tier!r}) exposes {sorted(leaks)} — the storage "
                f"allowances belong on storage_limits() until the allowance "
                f"gate's storage dimensions are unblocked")

    def test_enforcing_on_a_tier_limits_dict_stays_inert(self):
        """The end-to-end statement of the invariant above: the gate must be a
        no-op on the dict the loader actually hands out, so the storage years
        of #11758 cannot accidentally start refusing writes."""
        from tortoise.allowance_gate import enforce_allowances
        from tortoise.pricing import tier_limits

        limits = dict(tier_limits("solo"), org_id="probe-org")
        enforce_allowances(limits, org_id="probe-org", resource="points")
        enforce_allowances(limits, org_id="probe-org",
                           resource="documents")

    def test_unknown_tier_falls_back_to_free_for_storage_too(self):
        assert pricing.storage_limits("enterprise-unknown") == \
            pricing.storage_limits("free")


def test_solo_costs_nineteen_dollars():
    """Owner ruling 2026-11-07 (#11758 body): solo = $19. The plan card, the
    financial model and the 30% derivation all read this one cell.

    Note for a reader who finds this surprising: $19 is almost exactly the bound
    the existing per-tier margin model already documented ($19.13 at cap), so
    the ruling is not a new price out of nowhere.
    """
    assert pricing.tier_price("solo") == 19


def test_the_storage_rates_do_not_leak_into_the_write_op_overage():
    """The write-op overage is unchanged (still $5 per 10k, its own unit). A
    first pass at #11758 could have "generalised" the overage block and
    re-priced production write-op billing by accident."""
    assert pricing.overage_price_per_10k() == 5.0
    assert pricing.overage_tiers() == ["solo", "pro", "team"]
