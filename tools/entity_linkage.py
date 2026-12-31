"""Offline Wave 2B calibration, review preview and #12296 verdict diagnostic.

Run `uv run --extra linkage python -m tools.entity_linkage TRAIN.json TEST.json`.
Inputs are trusted, frozen exports for one tenant and visibility snapshot. Evaluation
must retain visibility of the training records, even though its labels are disjoint.
Each has tenant [org, graph], as_of (UTC), visible_ids, records keyed by ID (name, kind,
independently judged identity), references (the eligible target population),
mentions (the sample frozen before retrieval) and pairs. Include every sampled
mention once, even if it also appears in references or its top target is null. Each
pair has mention, target, optional pre-decision judge facts and features keyed by
FEATURES. Each feature supplies agree (bool), source_ids and optional valid_from,
valid_to and neighbor_ids. The exporter must qualify handles, filter source
bindings and compute overlap on admitted edges before constructing levels.

Use representative top-candidate samples, never balanced case-control data.
Only aggregate counts leave the CLI. No graph access, model deployment or merges.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — guard before Python 3.12 imports
    raise SystemExit(
        f"tools/entity_linkage.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — install the linkage extra and run "
        "`uv run python tools/entity_linkage.py TRAIN.json TEST.json`"
    )

import argparse
import hashlib
import json
import math
import subprocess
from collections import Counter, defaultdict
from datetime import datetime
from itertools import batched
from pathlib import Path
from time import monotonic

from tortoise.entity_verdict import BAND_MERGE, judge
from tortoise.entity_visibility import sources_visible

FEATURES = ("email", "domain", "handle", "affiliation", "role", "neighbor")
BATCH = 1300


def _ids(values):
    if not isinstance(values, list) or any(
        not isinstance(v, str) or not v or v.strip() != v for v in values
    ):
        raise ValueError("Expected a list of nonempty IDs")
    return frozenset(values)


def _instant(value):
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("Expected a timestamp with a UTC offset")
    return instant


def admit(row, visible, instant):
    """Apply the same dependency and missingness policy to fit and prediction."""
    endpoints = {row["mention"], row["target"]}
    if len(endpoints) != 2 or not endpoints <= visible:
        raise ValueError("Expected two distinct admitted endpoints")
    levels = [None] * len(FEATURES)
    sources, neighbors = set(), set()
    if row["features"].keys() - set(FEATURES):
        raise ValueError("Unknown comparison feature")
    for i, name in enumerate(FEATURES):
        evidence = row["features"].get(name)
        if evidence is None or (name == "domain" and levels[0] is not None):
            continue
        refs = _ids(evidence["source_ids"])
        adjacent = _ids(evidence.get("neighbor_ids", []))
        if not sources_visible(refs, visible) or not adjacent <= visible:
            continue
        if name == "neighbor" and not adjacent:
            continue
        if adjacent & endpoints or (refs | adjacent) & (sources | neighbors):
            continue
        start, end = evidence.get("valid_from"), evidence.get("valid_to")
        if name == "handle" and (not start or not end):
            continue
        if start is not None and _instant(start) > instant:
            continue
        if end is not None and _instant(end) <= instant:
            continue
        if type(evidence["agree"]) is not bool:
            raise ValueError("Expected a boolean agreement")
        levels[i] = evidence["agree"]
        sources.update(refs)
        neighbors.update(adjacent)
    return levels, sorted(sources), sorted(neighbors)


def _validate(data):
    records = data["records"]
    references = _ids(data["references"])
    mentions = _ids(data["mentions"])
    if len(mentions) != len(data["mentions"]) or mentions | references != records.keys():
        raise ValueError("Invalid sampled mention or reference population")
    visible = _ids(data["visible_ids"])
    if not references <= records.keys() or not records.keys() <= visible:
        raise ValueError("Incomplete or inaccessible reference population")
    identities = _ids([r["identity"] for r in records.values()])
    seen = set()
    unordered = set()
    for row in data["pairs"]:
        a, b = row["mention"], row["target"]
        if a not in records or a in seen or a == b or (b is not None and b not in references):
            raise ValueError("Invalid or repeated mention or target")
        if b is not None:
            key = frozenset((a, b))
            if key in unordered:
                raise ValueError("Repeated pair")
            unordered.add(key)
        seen.add(a)
    if not seen:
        raise ValueError("No labelled mentions")
    if seen != mentions:
        raise ValueError("Expected one top-candidate row per sampled mention")
    return identities


def _admitted(data):
    instant = _instant(data["as_of"])
    visible = _ids(data["visible_ids"])
    for row in data["pairs"]:
        if row["target"] is not None:
            levels, sources, neighbors = admit(row, visible, instant)
            if sources:
                yield row, levels, sources, neighbors


def _fit(data):
    """Estimate rates conditional on the frozen candidate generator, before batching."""
    counts = Counter()
    observations = defaultdict(Counter)
    for row, levels, _, _ in _admitted(data):
        a, b = (data["records"][row[key]] for key in ("mention", "target"))
        same = a["identity"] == b["identity"]
        counts[same] += 1
        for i, level in enumerate(levels):
            if level is not None:
                observations[i, same][level] += 1
    if not counts[True] or not counts[False]:
        raise ValueError("Calibration needs both matches and nonmatches")

    def rate(counter):
        return (counter[True] + 1) / (counter.total() + 2)

    rates = []
    for i in range(len(FEATURES)):
        m, u = observations[i, True], observations[i, False]
        # No contrast for this feature means a neutral likelihood ratio.
        rates.append((rate(m), rate(u)) if m and u else (0.5, 0.5))
    return counts[True] / counts.total(), rates


def _score(model, vectors):
    if sys.platform != "linux":
        raise RuntimeError("The capped linkage worker requires Linux")
    prior, rates = model
    if (
        not 0 < prior < 1
        or len(rates) != len(FEATURES)
        or any(not 0 < p < 1 for rate in rates for p in rate)
        or not 1 <= len(vectors) <= BATCH
        or any(
            len(v) != len(FEATURES) or any(x is not None and type(x) is not bool for x in v)
            for v in vectors
        )
    ):
        raise ValueError("Invalid model or comparison batch")
    child = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).with_name("_entity_linkage_worker.py"))],
        input=json.dumps([prior, rates, vectors], allow_nan=False),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env={
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "MALLOC_ARENA_MAX": "2",
        },
    )
    rows, peak = json.loads(child.stdout)
    if not 0 < peak * 1024 <= 512_000_000 or len(rows) != len(vectors):
        raise ValueError("Incomplete or over-budget linkage result")
    prior_weight = math.log2(prior / (1 - prior))
    scores = []
    for i, (left, right, probability, weights) in enumerate(sorted(rows)):
        if (left, right) != (2 * i, 2 * i + 1):
            raise ValueError("Misaligned linkage result")
        for level, (m, u), weight in zip(vectors[i], rates, weights, strict=True):
            expected = 0 if level is None else math.log2(m / u if level else (1 - m) / (1 - u))
            if not math.isclose(weight, expected, abs_tol=1e-8):
                raise ValueError("Incorrect feature contribution")
        expected = 1 / (1 + math.exp2(-prior_weight - sum(weights)))
        if not 0 <= probability <= 1 or not math.isclose(probability, expected, abs_tol=1e-8):
            raise ValueError("Incorrect linkage probability")
        scores.append(
            dict(
                probability=probability,
                prior_weight=prior_weight,
                contributions=dict(zip(FEATURES, weights, strict=True)),
            )
        )
    return scores, peak


def _metrics(edges, records, positives):
    # Components are a counterfactual diagnostic only. Count implied errors
    # without materialising the square of each component.
    adjacency = defaultdict(set)
    wrong = 0
    for a, b in edges:
        adjacency[a].add(b)
        adjacency[b].add(a)
        wrong += records[a]["identity"] != records[b]["identity"]
    false_pairs = 0
    while adjacency:
        todo = {next(iter(adjacency))}
        groups = Counter()
        while todo:
            node = todo.pop()
            if node in adjacency:
                groups[records[node]["identity"]] += 1
                todo.update(adjacency.pop(node))
        false_pairs += (groups.total() ** 2 - sum(n * n for n in groups.values())) // 2
    correct = len(edges) - wrong
    return dict(
        correct=correct,
        wrong=wrong,
        precision=correct / len(edges) if edges else None,
        recall=correct / positives if positives else None,
        indirect_false_pairs=false_pairs - wrong,
    )


def evaluate(data):
    """Compare the existing judge with always taking the same frozen top choice."""
    _validate(data)
    records = data["records"]
    references = set(data["references"])
    reference_counts = Counter(records[r]["identity"] for r in references)
    base, accepted = [], []
    positives = 0
    for row in data["pairs"]:
        a, b = row["mention"], row["target"]
        positives += reference_counts[records[a]["identity"]] > int(a in references)
        if b is None:
            continue
        base.append((a, b))
        if judge(records[a], records[b], row.get("facts"))["band"] == BAND_MERGE:
            accepted.append((a, b))
    baseline = _metrics(base, records, positives)
    verdict = _metrics(accepted, records, positives)
    passed = bool(
        positives
        and accepted
        and verdict["precision"] >= 0.98
        and verdict["precision"] > baseline["precision"]
        and not verdict["indirect_false_pairs"]
    )
    return dict(
        baseline=baseline,
        judge=verdict,
        positives=positives,
        no_candidate=len(data["pairs"]) - len(base),
        passed=passed,
    )


def run(train, test):
    """Return an internal preview, never a live Clarify item."""
    if train["tenant"] != test["tenant"] or len(train["tenant"]) != 2 or not _ids(train["tenant"]):
        raise ValueError("Expected one tenant and graph")
    if _validate(train) & _validate(test) or train["records"].keys() & test["records"].keys():
        raise ValueError("Calibration and evaluation identities must be disjoint")
    # Never apply a privately fitted model to an export with narrower access.
    if not _ids(train["visible_ids"]) <= _ids(test["visible_ids"]):
        raise ValueError("Evaluation lacks calibration scope")
    model = _fit(train)
    version = hashlib.sha256(json.dumps([FEATURES, model]).encode()).hexdigest()
    proposals = []
    elapsed = 0.0
    peak = 0
    squared_error = 0.0
    compared = 0
    for batch in batched(_admitted(test), BATCH):
        start = monotonic()
        scores, rss = _score(model, [item[1] for item in batch])
        elapsed += monotonic() - start
        peak = max(peak, rss)
        for (row, levels, sources, neighbors), score in zip(batch, scores, strict=True):
            a, b = row["mention"], row["target"]
            same = test["records"][a]["identity"] == test["records"][b]["identity"]
            compared += 1
            squared_error += (score["probability"] - same) ** 2
            if not any(score["contributions"].values()):
                continue
            proposals.append(
                dict(
                    entity_ids=[a, b, *neighbors],
                    source_ids=sources,
                    payload=dict(
                        candidate_id=a,
                        survivor_id=b,
                        model=version,
                        requires_explicit_review=True,
                        auto_mergeable=False,
                        evidence={
                            name: dict(
                                agreement=level,
                                source_ids=sorted(_ids(row["features"][name]["source_ids"])),
                                neighbor_ids=sorted(
                                    _ids(row["features"][name].get("neighbor_ids", []))
                                ),
                            )
                            for name, level in zip(FEATURES, levels, strict=True)
                            if level is not None
                        },
                        **score,
                    ),
                )
            )
    if not proposals:
        raise ValueError("No eligible evaluation pairs")
    return dict(
        proposals=proposals,
        model=version,
        peak_rss_kib=peak,
        worker_seconds=elapsed,
        verdict=evaluate(test),
        compared=compared,
        brier_score=squared_error / compared,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("train", type=Path)
    parser.add_argument("test", type=Path)
    args = parser.parse_args()
    result = run(json.loads(args.train.read_text()), json.loads(args.test.read_text()))
    result["preview_count"] = len(result.pop("proposals"))
    print(json.dumps(result, indent=2))
    return 0 if result["verdict"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
