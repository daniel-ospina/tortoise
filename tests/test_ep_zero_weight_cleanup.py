"""#4749 — a final operator weight of zero leaves no stale EP message.

These tests inject a final weight of zero independently of the relevance
curve. The factor must then be indistinguishable from an absent
link on a fresh solve, on a warm 1x -> 0x -> restored graph (with and without
``warm_start=True``), and after restoration. Clearing happens before damping or
warm-start censoring can retain a previous message.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager

import pytest

import tortoise.weights as W
from tortoise.ep import TortoiseEP
from tortoise.sdk import TortoiseSDK

MECHANISMS = {
    "impl_bidirectional": {
        "nodes": {"s": (10.0, 1.0), "t": (1.0, 1.0)},
        "inputs": ["s", "t"],
        "op_type": "IMPL",
        "direction": "<->",
        "kwargs": {},
    },
    "nand_directed": {
        "nodes": {"s": (10.0, 1.0), "t": (10.0, 1.0)},
        "inputs": ["s", "t"],
        "op_type": "NAND",
        "direction": "->",
        "kwargs": {},
    },
    "coherence_one_way": {
        "nodes": {"s": (0.5, 9.5), "t": (1.0, 1.0)},
        "inputs": ["s", "t"],
        "op_type": "coherence",
        "direction": "->",
        "kwargs": {"semantics": "dependsOn"},
    },
    "coherence_mutual": {
        "nodes": {"s": (0.5, 9.5), "t": (1.0, 1.0)},
        "inputs": ["s", "t"],
        "op_type": "coherence",
        "direction": "<->",
        "kwargs": {"semantics": "dependsOn"},
    },
    "nand_mutually_exclusive": {
        "nodes": {"s": (10.0, 1.0), "t": (10.0, 1.0)},
        "inputs": ["s", "t"],
        "op_type": "NAND",
        "direction": "<->",
        "kwargs": {"label": "mutuallyExclusive"},
    },
    "nary_impl": {
        "nodes": {
            "s": (10.0, 1.0),
            "t1": (1.0, 1.0),
            "t2": (1.0, 1.0),
        },
        "inputs": ["s", "t1", "t2"],
        "op_type": "IMPL",
        "direction": "->",
        "kwargs": {},
    },
    "nary_nand_mutual": {
        "nodes": {
            "a": (10.0, 1.0),
            "b": (10.0, 1.0),
            "c": (1.0, 1.0),
        },
        "inputs": ["a", "b", "c"],
        "op_type": "NAND",
        "direction": "<->",
        "kwargs": {"label": "mutuallyExclusive"},
    },
}


class Fixture:
    def __init__(self, root, tag, spec):
        self.root = root / tag
        self.root.mkdir(parents=True, exist_ok=True)
        events = self.root / "events"
        events.mkdir(exist_ok=True)
        self.sdk = TortoiseSDK(
            db_path=str(self.root / "t.db"),
            event_log_path=str(events / "events.jsonl"),
            namespace=f"zero_weight_{tag}_{uuid.uuid4().hex[:8]}",
        )
        self.proj = self.sdk._get_proj()
        self.ids = {}
        for name, (a, b) in spec["nodes"].items():
            pid = self.sdk._create_point(
                "statement", f"{tag} {name}", dedup=False)["id"]
            self.sdk._set_point_baseline(pid, a, b)
            self.ids[name] = pid
        self.op_ids = []
        if spec.get("inputs"):
            op_id = self.sdk._create_operator(
                spec["op_type"],
                self.ids[spec["inputs"][0]],
                [self.ids[n] for n in spec["inputs"][1:]],
                direction=spec["direction"],
                **spec["kwargs"],
            )["id"]
            self.op_ids.append(op_id)

    def close(self):
        self.sdk.close()


@contextmanager
def fixture(tmp_path, tag, spec):
    fx = Fixture(tmp_path, tag, spec)
    try:
        yield fx
    finally:
        fx.close()


@contextmanager
def patched_weights(overrides):
    orig = W.compute_operator_weights_batch

    def patched(proj_arg, ids, **kwargs):
        out = orig(proj_arg, ids, **kwargs)
        for oid, value in overrides.items():
            if oid in out:
                out[oid] = float(value)
        return out

    W.compute_operator_weights_batch = patched
    try:
        yield
    finally:
        W.compute_operator_weights_batch = orig


def solve(fx, weight_overrides=None, *, warm_start=False, seeds=None, max_iter=50):
    proj = fx.proj
    if seeds is None:
        seeds = [
            r[0]
            for r in proj.g.ro_query(
                "MATCH (o:Point) WHERE o.is_operator = true "
                "AND (o.status IS NULL OR o.status = 'live') "
                "RETURN o.id"
            ).result_set
        ]
    evidence = {
        r[0]: (float(r[1]), float(r[2]))
        for r in proj.g.ro_query(
            "MATCH (n:Point) WHERE n.baseline_set = true "
            "AND n.ep_alpha IS NOT NULL AND n.ep_beta IS NOT NULL "
            "RETURN n.id, n.ep_alpha, n.ep_beta"
        ).result_set
    }
    overrides = dict(weight_overrides or {})
    with patched_weights(overrides):
        ep = TortoiseEP(
            proj,
            damping=0.5,
            n_quad=8,
            max_iter=max_iter,
            tol=1e-4,
            evidence=evidence,
        )
        ep.run(seeds, max_hops=None, warm_start=warm_start)
    return {
        name: posterior_mean(fx, pid) for name, pid in fx.ids.items()
    }


def posterior_mean(fx, pid):
    row = fx.proj.g.ro_query(
        "MATCH (n:Point {id:$id}) "
        "RETURN n.posterior_alpha, n.posterior_beta, n.ep_alpha, n.ep_beta",
        params={"id": pid},
    ).result_set[0]
    pa, pb, ea, eb = row
    a = float(pa) if pa is not None else float(ea)
    b = float(pb) if pb is not None else float(eb)
    return a / (a + b)


def edge_messages(fx):
    rows = fx.proj.g.ro_query(
        "MATCH (a:Point)-[r:IMPL|NAND]->(b:Point) "
        "RETURN a.id, b.id, type(r), "
        "       coalesce(r.msg_alpha, 0.0), coalesce(r.msg_beta, 0.0), "
        "       coalesce(r.back_msg_alpha, 0.0), coalesce(r.back_msg_beta, 0.0)"
    ).result_set
    return {
        (src, tgt, rel): (float(ma), float(mb), float(ba), float(bb))
        for src, tgt, rel, ma, mb, ba, bb in rows
    }


def assert_messages_zero(messages, op_ids):
    assert set(op_ids) <= {key[0] for key in messages}
    for key, slots in messages.items():
        if key[0] in op_ids:
            assert all(abs(v) < 1e-12 for v in slots), (
                f"zero-weight factor left stale message on {key}: {slots}"
            )


def assert_messages_match(actual, expected, op_ids=None, tol=1e-5):
    for key, slots in actual.items():
        if op_ids is not None and key[0] not in op_ids:
            continue
        assert key in expected
        for got, want in zip(slots, expected[key], strict=True):
            assert got == pytest.approx(want, abs=tol), (
                f"message mismatch on {key}: {slots} vs {expected[key]}"
            )


def prior_means(spec):
    return {
        name: a / (a + b) for name, (a, b) in spec["nodes"].items()
    }


@pytest.mark.parametrize("mechanism", list(MECHANISMS))
def test_zero_weight_has_no_stale_influence_and_restores(tmp_path, mechanism):
    spec = MECHANISMS[mechanism]
    priors = prior_means(spec)

    # Fresh solve at zero weight equals the absent-link control (each claim
    # stays at its prior mean) and leaves every edge slot cleared.
    with fixture(tmp_path, f"fresh_{mechanism}", spec) as fx:
        means = solve(fx, {fx.op_ids[0]: 0.0})
        for name, expected in priors.items():
            assert means[name] == pytest.approx(expected, abs=1e-6), name
        assert_messages_zero(edge_messages(fx), fx.op_ids)

    # Warm 1x -> 0x -> restore, for both warm-start settings.
    for warm_start in (False, True):
        with fixture(tmp_path, f"warm_{mechanism}_{warm_start}", spec) as fx:
            normal = solve(fx, warm_start=warm_start)
            normal_messages = edge_messages(fx)
            assert any(abs(v) > 1e-9 for slots in normal_messages.values() for v in slots)
            zero = solve(fx, {fx.op_ids[0]: 0.0}, warm_start=warm_start)
            for name, expected in priors.items():
                assert zero[name] == pytest.approx(expected, abs=1e-6), (
                    name, warm_start, zero[name], expected
                )
            assert_messages_zero(edge_messages(fx), fx.op_ids)

            restored = solve(fx, warm_start=warm_start)
            for name, expected in normal.items():
                assert restored[name] == pytest.approx(expected, abs=5e-4), (
                    name, warm_start, restored[name], expected
                )
            assert_messages_match(
                edge_messages(fx), normal_messages, fx.op_ids, tol=1e-3)


def test_direct_edge_zero_weight_clears_both_slots_and_restores(tmp_path):
    sdk = TortoiseSDK(db_path=str(tmp_path / "direct.db"))
    try:
        proj = sdk._get_proj()
        s = sdk._create_point("statement", "direct s", dedup=False)["id"]
        t = sdk._create_point("statement", "direct t", dedup=False)["id"]
        sdk._set_point_baseline(s, 10.0, 1.0)
        sdk._set_point_baseline(t, 1.0, 1.0)
        proj.g.query(
            "MATCH (a:Point {id:$s}), (b:Point {id:$t}) "
            "CREATE (a)-[:IMPL {direction:'<->', weight:4.0}]->(b)",
            params={"s": s, "t": t},
        )

        class Fx:
            def __init__(self):
                self.proj = proj
                self.ids = {"s": s, "t": t}
                self.op_ids = []

        fx = Fx()
        normal = solve(fx, seeds=[s, t])
        normal_messages = edge_messages(fx)
        assert any(
            abs(v) > 1e-9
            for slots in normal_messages.values() for v in slots
        )

        proj.g.query(
            "MATCH (:Point {id:$s})-[r:IMPL]->(:Point {id:$t}) "
            "SET r.weight = 0.0",
            params={"s": s, "t": t},
        )
        zero = solve(fx, seeds=[s, t])
        assert zero["s"] == pytest.approx(10.0 / 11.0, abs=1e-6)
        assert zero["t"] == pytest.approx(1.0 / 2.0, abs=1e-6)
        for slots in edge_messages(fx).values():
            assert all(abs(v) < 1e-12 for v in slots), slots

        proj.g.query(
            "MATCH (:Point {id:$s})-[r:IMPL]->(:Point {id:$t}) "
            "SET r.weight = 4.0",
            params={"s": s, "t": t},
        )
        restored = solve(fx, seeds=[s, t])
        assert restored["s"] == pytest.approx(normal["s"], abs=1e-5)
        assert restored["t"] == pytest.approx(normal["t"], abs=1e-5)
        assert_messages_match(edge_messages(fx), normal_messages, tol=1e-4)
    finally:
        sdk.close()


def named_messages(fx):
    names = {pid: name for name, pid in fx.ids.items()}
    for i, op_id in enumerate(fx.op_ids):
        names[op_id] = f"op{i}"
    return {
        (names.get(src, src), names.get(tgt, tgt), rel): slots
        for (src, tgt, rel), slots in edge_messages(fx).items()
    }


def test_mixed_mutually_exclusive_rivals_clear_only_zero_weight(tmp_path):
    spec = {
        "nodes": {"s1": (10.0, 1.0), "s2": (10.0, 1.0), "t": (10.0, 1.0)},
        "inputs": [],
        "op_type": None,
        "direction": None,
        "kwargs": {},
    }

    def build(tag, include_zero_rival):
        fx = Fixture(tmp_path, tag, spec)
        fx.op_ids.append(fx.sdk._create_operator(
            "NAND", fx.ids["s1"], [fx.ids["t"]],
            direction="<->", label="mutuallyExclusive",
        )["id"])
        if include_zero_rival:
            fx.op_ids.append(fx.sdk._create_operator(
                "NAND", fx.ids["s2"], [fx.ids["t"]],
                direction="<->", label="mutuallyExclusive",
            )["id"])
        return fx

    control = build("mixed_control", include_zero_rival=False)
    try:
        control_means = solve(control)
        control_messages = named_messages(control)
    finally:
        control.close()

    for warm_start in (False, True):
        fx = build(f"mixed_warm_{warm_start}", include_zero_rival=True)
        try:
            op1, op2 = fx.op_ids
            normal = solve(fx, warm_start=warm_start)
            normal_messages = edge_messages(fx)
            zero = solve(fx, {op2: 0.0}, warm_start=warm_start)
            assert zero["t"] == pytest.approx(
                control_means["t"], abs=1e-4), (
                    warm_start, zero, control_means)
            assert zero["s1"] == pytest.approx(
                control_means["s1"], abs=1e-4)
            messages = named_messages(fx)
            assert all(
                all(abs(v) < 1e-12 for v in slots)
                for key, slots in messages.items() if key[0] == "op1"
            )
            assert_messages_match(
                {k: v for k, v in messages.items() if k[0] == "op0"},
                {k: v for k, v in control_messages.items() if k[0] == "op0"},
                tol=1e-3)

            restored = solve(fx, warm_start=warm_start)
            assert restored["t"] == pytest.approx(normal["t"], abs=5e-4)
            assert_messages_match(
                edge_messages(fx), normal_messages, [op1, op2], tol=1e-3)
        finally:
            fx.close()


def test_uninvolved_edges_unaffected_by_zero_weight(tmp_path):
    spec = {
        "nodes": {
            "s": (10.0, 1.0),
            "t": (1.0, 1.0),
            "u": (10.0, 1.0),
            "v": (1.0, 1.0),
        },
        "inputs": ["s", "t"],
        "op_type": "IMPL",
        "direction": "<->",
        "kwargs": {},
    }
    with fixture(tmp_path, "uninvolved", spec) as fx:
        op_zero = fx.op_ids[0]
        op_other = fx.sdk._create_operator(
            "IMPL", fx.ids["u"], [fx.ids["v"]], direction="<->",
        )["id"]
        fx.op_ids.append(op_other)

        solve(fx)
        before_means = {
            name: posterior_mean(fx, pid) for name, pid in fx.ids.items()
        }
        before_messages = edge_messages(fx)

        solve(fx, {op_zero: 0.0})
        after_means = {
            name: posterior_mean(fx, pid) for name, pid in fx.ids.items()
        }
        after_messages = edge_messages(fx)
        for name in ("u", "v"):
            assert after_means[name] == pytest.approx(
                before_means[name], abs=1e-3)
        assert_messages_match(
            after_messages, before_messages, [op_other], tol=1e-3)


def test_first_pass_excludes_previous_rival_before_reading_cavities(tmp_path):
    spec = {
        "nodes": {"old": (10.0, 1.0), "shared": (10.0, 1.0), "new": (1.0, 1.0)},
        "inputs": [],
    }

    def first_pass(tag, clear_before_solve):
        with fixture(tmp_path, tag, spec) as fx:
            def rival(name):
                return fx.sdk._create_operator(
                    "NAND", fx.ids[name], [fx.ids["shared"]],
                    direction="<->", label="mutuallyExclusive",
                )["id"]

            old = rival("old")
            rival("new")
            solve(fx)
            assert any(abs(v) > 1e-9 for v in edge_messages(fx)[
                (old, fx.ids["shared"], "NAND")])
            if clear_before_solve:
                fx.proj.g.query(
                    "MATCH (:Point {id:$id})-[r:NAND]->(:Point) "
                    "SET r.msg_alpha=0.0, r.msg_beta=0.0",
                    params={"id": old},
                )
            return solve(fx, {old: 0.0}, max_iter=1)["new"]

    assert first_pass("switched", False) == pytest.approx(
        first_pass("precleared", True), abs=1e-9)


def test_zero_weight_scenario_clears_interior_without_persisting(tmp_path):
    spec = MECHANISMS["nand_mutually_exclusive"]
    with fixture(tmp_path, "scenario_zero", spec) as fx:
        committed = solve(fx)
        before = edge_messages(fx)
        tid = fx.ids["t"]
        expected = prior_means(spec)["t"]
        assert abs(committed["t"] - expected) > 1e-3
        with patched_weights({fx.op_ids[0]: 0.0}):
            result = TortoiseEP(fx.proj).scenario([tid], max_iter=1)
        assert result["basis"]["factors"] == 1
        assert result["nodes"][tid]["confidence"] == pytest.approx(expected, abs=1e-5)
        assert edge_messages(fx) == before
        for name, pid in fx.ids.items():
            assert posterior_mean(fx, pid) == committed[name]


def test_scenario_boundary_excludes_zero_rival_without_changing_committed_state(tmp_path):
    spec = {
        "nodes": {"old": (10.0, 1.0), "shared": (10.0, 1.0), "new": (1.0, 1.0)},
        "inputs": [],
    }
    with fixture(tmp_path, "boundary", spec) as fx:
        shared = fx.ids["shared"]
        old, new = (fx.ids[k] for k in ("old", "new"))
        disabled, active = [
            fx.sdk._create_operator(
                "NAND", pid, [shared], direction="<->", label="mutuallyExclusive",
            )["id"] for pid in (old, new)
        ]
        normal = solve(fx)
        before = edge_messages(fx)
        for op in (disabled, active):
            assert any(abs(v) > 1e-9 for v in before[op, shared, "NAND"])

        def scenario():
            with patched_weights({disabled: 0.0}):
                answer = TortoiseEP(fx.proj).scenario([old, new], max_iter=1)
            assert answer["basis"]["factors"] == 2
            assert set(answer["nodes"]) == {old, new}
            return answer["nodes"][new]["confidence"]

        result = scenario()
        assert edge_messages(fx) == before
        for name, pid in fx.ids.items():
            assert posterior_mean(fx, pid) == normal[name]

        # Control keeps the same committed marginal and the active message.
        fx.proj.g.query(
            "MATCH (:Point {id:$op})-[r:NAND]->(:Point {id:$shared}) "
            "SET r.msg_alpha=0.0, r.msg_beta=0.0",
            params={"op": disabled, "shared": shared},
        )
        assert posterior_mean(fx, shared) == normal["shared"]
        assert result == pytest.approx(scenario(), abs=1e-9)
