"""Behaviour of the offline review instrument. No fixture estimates production accuracy."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import subprocess
import sys

import pytest

from tools import entity_linkage as er


def _feature(agree, source, **extra):
    return dict(agree=agree, source_ids=[source], **extra)


def _sample(prefix):
    def node(i):
        return f"{prefix}{i}"

    records = {
        node(i): {"name": name, "kind": "tool", "identity": node(identity)}
        for i, (name, identity) in enumerate(
            [
                ("Beta", 0),
                ("Acme", 0),
                ("Acme", 2),
                ("C++", 3),
                ("C#", 4),
                ("Acme 2025", 5),
                ("Acme 2026", 6),
                ("Beta Co", 0),
            ]
        )
    }
    pairs = []
    for i, j in [(0, 1), (1, 2), (3, 4), (5, 6), (7, None)]:
        features = (
            {}
            if j is None
            else {
                "email": _feature(i == 0, "crm"),
                "domain": _feature(True, "site"),
                "role": _feature(True, "crm"),
                "neighbor": _feature(i == 0, "notes", neighbor_ids=["team"]),
            }
        )
        pairs.append(
            dict(mention=node(i), target=node(j) if j is not None else None, features=features)
        )
    return dict(
        as_of="2026-01-01T00:00:00Z",
        tenant=["org", "graph"],
        records=records,
        pairs=pairs,
        mentions=[node(i) for i in (0, 1, 3, 5, 7)],
        references=[node(i) for i in (1, 2, 4, 6)],
        visible_ids=[*records, "crm", "site", "team", "notes"],
    )


def test_frozen_judge_counts_misses_and_indirect_false_pairs():
    data = _sample("a")
    metrics = er.evaluate(data)
    assert metrics["baseline"]["wrong"] == 3
    assert metrics["judge"]["wrong"] == 2
    for name in ("baseline", "judge"):
        assert metrics[name]["recall"] == 0.5
        assert metrics[name]["indirect_false_pairs"] == 1
    assert not metrics["passed"]
    test = _sample("b")
    test["visible_ids"].extend(data["records"])
    test["records"]["b0"]["identity"] = "a0"
    with pytest.raises(ValueError, match="identities must be disjoint"):
        er.run(data, test)
    with pytest.raises(ValueError):
        er.evaluate({**data, "pairs": []})
    for omitted in ("a1", "a7"):
        incomplete = [row for row in data["pairs"] if row["mention"] != omitted]
        with pytest.raises(ValueError, match="one top-candidate"):
            er.evaluate({**data, "pairs": incomplete})


def test_diagnostic_requires_both_precision_and_improvement():
    data = _sample("a")
    # Retain one true match, a year conflict and a miss. Add independent
    # pairs to exercise both sides of the exact 49/50 precision boundary.
    del data["pairs"][1:3]
    del data["mentions"][1:3]
    del data["records"]["a3"]
    assert er.evaluate(data)["passed"]
    data["pairs"][1]["target"] = None
    assert not er.evaluate(data)["passed"]
    data["pairs"][1]["target"] = "a6"
    for i in range(49):
        a, b = f"mention{i}", f"ref{i}"
        data["records"][a] = dict(name="Same", identity=a)
        data["records"][b] = dict(name="Same", identity=b if i == 0 else a)
        data["visible_ids"].extend([a, b])
        data["references"].append(b)
        data["mentions"].append(a)
        data["pairs"].append(dict(mention=a, target=b))
        if i in (47, 48):
            assert er.evaluate(data)["passed"] == (i == 48)


def test_private_dependencies_missing_and_expired_evidence_are_neutral():
    data = _sample("a")
    row = data["pairs"][0]
    features = row["features"]
    features["handle"] = _feature(
        True, "notes", valid_from="2024-01-01T00:00:00Z", valid_to="2025-01-01T00:00:00Z"
    )
    features["affiliation"] = _feature(True, "hidden")
    data["visible_ids"].remove("team")
    levels, sources, neighbors = er.admit(
        row, frozenset(data["visible_ids"]), er._instant(data["as_of"])
    )
    assert levels == [True, None, None, None, None, None]
    assert sources == ["crm"] and not neighbors
    del features["email"]
    del features["role"]
    assert er.admit(row, frozenset(data["visible_ids"]), er._instant(data["as_of"]))[0] == [
        None,
        True,
        None,
        None,
        None,
        None,
    ]
    data["visible_ids"].remove("a1")
    with pytest.raises(ValueError):
        er.admit(row, frozenset(data["visible_ids"]), er._instant(data["as_of"]))
    train, test = _sample("a"), _sample("b")
    test["visible_ids"].extend(train["records"])
    for tenant in (["org", "other"], ["other", "graph"]):
        with pytest.raises(ValueError, match="tenant and graph"):
            er.run(train, {**test, "tenant": tenant})


@pytest.mark.skipif(sys.platform != "linux", reason="Linux RLIMIT_AS and ru_maxrss")
def test_worker_capped_and_contributions_reconstruct_review_only_scores():
    if importlib.util.find_spec("splink") is None:
        if os.environ.get("GITHUB_JOB") == "test-carve-out":
            pytest.fail("The platform CI shard must install the linkage extra")
        pytest.skip("Install the optional linkage extra")
    train, test = _sample("train"), _sample("test")
    test["visible_ids"].extend(train["records"])
    for n in range(1296):
        key = f"extra{n}"
        test["visible_ids"].append(key)
        test["mentions"].append(key)
        test["records"][key] = dict(name="Other", kind="tool", identity=key)
        test["pairs"].append(
            dict(mention=key, target="test1", features={"email": _feature(False, "crm")})
        )
    result = er.run(train, test)
    assert 0 < result["peak_rss_kib"] * 1024 <= 512_000_000
    assert result["worker_seconds"] > 0
    assert len(result["proposals"]) == 1300
    assert 0 < result["brier_score"] < 0.25
    first, other = result["proposals"][:2]
    assert first["source_ids"] == ["crm", "notes"]
    assert first["payload"]["evidence"] == {
        "email": dict(agreement=True, source_ids=["crm"], neighbor_ids=[]),
        "neighbor": dict(agreement=True, source_ids=["notes"], neighbor_ids=["team"]),
    }
    assert set(first["entity_ids"]) == {"test0", "test1", "team"}
    assert "Acme" not in json.dumps(result["proposals"])
    assert first["payload"]["probability"] > other["payload"]["probability"]
    for proposal in result["proposals"]:
        payload = proposal["payload"]
        assert payload["requires_explicit_review"] and not payload["auto_mergeable"]
        weights = payload["contributions"]
        assert weights["domain"] == weights["role"] == 0
        log_odds = payload["prior_weight"] + sum(weights.values())
        assert payload["probability"] == pytest.approx(1 / (1 + math.exp2(-log_odds)))


def test_incomplete_worker_and_invalid_exports_cannot_pass(monkeypatch):
    train, test = _sample("train"), _sample("test")
    test["pairs"][0]["features"] = {}
    with pytest.raises(ValueError, match="scope"):
        er.run(train, test)
    test["visible_ids"].extend(train["records"])
    train["visible_ids"].append("private")
    with pytest.raises(ValueError, match="scope"):
        er.run(train, test)
    train["visible_ids"].pop()
    test["pairs"].append(dict(mention="test2", target="test1", features={}))
    test["mentions"].append("test2")
    with pytest.raises(ValueError, match="Repeated pair"):
        er.evaluate(test)
    test["pairs"].pop()
    test["mentions"].pop()
    if sys.platform != "linux":
        return

    def fail(command, **kwargs):
        _, _, inputs = json.loads(kwargs["input"])
        assert len(inputs) == 3
        assert all(level is None or type(level) is bool for vector in inputs for level in vector)
        assert "TORTOISE_DB_URI" not in kwargs["env"]
        return subprocess.CompletedProcess(command, 0, stdout="[[],12345]")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match="Incomplete"):
        er.run(train, test)

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        er.run(train, test)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux worker protocol")
def test_worker_cannot_substitute_a_weight_or_probability(monkeypatch):
    model = (0.5, [(0.75, 0.25)] * len(er.FEATURES))
    vectors = [[True, *([None] * (len(er.FEATURES) - 1))]]

    def fake(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps([[row], 12345]))

    monkeypatch.setattr(subprocess, "run", fake)
    # The first substitution is internally consistent but uses the wrong rate.
    row = [0, 1, 0.5, [0] * len(er.FEATURES)]
    with pytest.raises(ValueError, match="feature contribution"):
        er._score(model, vectors)
    row[3][0] = math.log2(3)
    with pytest.raises(ValueError, match="linkage probability"):
        er._score(model, vectors)
