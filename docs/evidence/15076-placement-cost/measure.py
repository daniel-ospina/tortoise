"""#15076 — re-run the cost and the order-equivalence claims.

WHY THIS FILE EXISTS. The plan's perf/differential figures were first measured in
a `/tmp` probe, which is NOT a shareable artifact: a dispatched builder's `/tmp`
does not contain it, and nothing in the repo could re-derive the numbers the
docstring quotes. So the measurements live here, re-runnable, against the
committed implementation and the SHIPPED body (kept verbatim in the test module
as the differential's authority).

    python docs/evidence/15076-placement-cost/measure.py            # full table
    python docs/evidence/15076-placement-cost/measure.py --pages 2000

It measures, on THIS box:
  1. the differential — the shipped placement vs the tagged one over seeded
     random pages (chains, cycles, self-naming rows, absent successors,
     duplicate/empty ids, `page_limit` over `-1 … n+1`);
  2. the three 30 000-row shapes through `StateRanker.rerank` — the widest
     REACHABLE pool (`_recall_state` reads `max(limit * 3, 30)` with
     `limit <= 10000`), where a single chain used to spend 160.96 s against
     #3834's 10 s wait bound;
  3. the deterministic work bounds (one `_row_id` per row; zero positional
     `list.index`/`pop`/`insert` calls inside the placement), which is what
     stops a faster machine from shipping the O(n²) scan green on wall clock.

HISTORICAL FIGURES ARE NOT RE-PRINTED HERE. The shipped-vs-tagged table on the
pre-change implementation (0.042 / 3.889 / 17.858 / 158.582 / 74.883 s) was
measured by the lane that filed the issue and is quoted on #15076 with its
command; this script can only time the code that is in the tree.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import random
import sys
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
sys.path.insert(0, REPO)

import tortoise.ranking as ranking  # noqa: E402
from tortoise.ranking import StateRanker  # noqa: E402

TEST_FILE = os.path.join(REPO, "tests", "test_14721_superseded_never_outranks.py")


def _test_module():
    """The test module as a module: it holds the frozen shipped body + the generator."""
    spec = importlib.util.spec_from_file_location("t14721", TEST_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def differential(pages: int) -> tuple[int, int]:
    tmod = _test_module()
    rng = random.Random(tmod.RANDOM_SEED)
    mismatches = 0
    with_page_limit = 0
    for _ in range(pages):
        rows, page_limit = tmod._random_page(rng)
        if page_limit is not None:
            with_page_limit += 1
        want = [r["content"] for r in
                tmod._reference_placement([dict(r) for r in rows], page_limit=page_limit)]
        got = [r["content"] for r in
               ranking._superseded_below_successor([dict(r) for r in rows], page_limit=page_limit)]
        if got != want:
            mismatches += 1
    return mismatches, with_page_limit


def timings(n: int) -> list[tuple[str, float, bool]]:
    tmod = _test_module()
    out = []
    # ⛔ `fan_in` is measured at BOTH successor positions: the docstring quotes
    # "mid-page or last", and the mid-page fixture alone can never produce the
    # last one (the script must measure what the claim says it measures).
    shapes = [("chain", None), ("scattered", None),
              ("fan_in (hub mid-page)", None), ("fan_in (hub last)", n - 1)]
    for shape, hub_at in shapes:
        rows = tmod._page(n, shape="fan_in" if shape.startswith("fan_in") else shape)
        if hub_at is not None:
            rows = [r for r in rows if r["id"] != "pt_hub"]
            rows.insert(hub_at, {"id": "pt_hub", "content": "pt_hub",
                                 "scores": {"rrf": 1.0}, "state_confidence": 0.5,
                                 "state_has_ep": True, "state_degree": 0, "status": "live"})
        started = time.perf_counter()
        ids = [r["id"] for r in StateRanker().rerank([dict(r) for r in rows])]
        elapsed = time.perf_counter() - started
        resolved = len(ids) == n and len(set(ids)) == n
        if shape == "chain":
            resolved = resolved and ids == [f"pt_c{i:04d}" for i in reversed(range(n))]
        else:
            pos = {rid: i for i, rid in enumerate(ids)}
            resolved = resolved and all(
                pos[row["superseded_by"]["id"]] < pos[row["id"]]
                for row in rows if row.get("superseded_by"))
        out.append((shape, elapsed, resolved))
    return out


def work_bounds() -> tuple[int, int, dict[str, int]]:
    tmod = _test_module()
    n = 100
    rows = tmod._page(n, shape="chain")
    real_row_id = ranking._row_id
    calls = [0]

    def counting_row_id(row: dict) -> str:
        calls[0] += 1
        return real_row_id(row)

    ranking._row_id = counting_row_id
    try:
        ranking._superseded_below_successor([dict(r) for r in rows])
    finally:
        ranking._row_id = real_row_id

    rows200 = tmod._page(200, shape="chain")
    counts = {"index": 0, "pop": 0, "insert": 0}

    def profiler(frame: object, event: str, arg: object) -> None:
        if event != "c_call":
            return
        name = getattr(arg, "__name__", "")
        if name not in counts:
            return
        owner = getattr(arg, "__self__", None)
        if owner is not None and not isinstance(owner, list):
            return
        counts[name] += 1

    sys.setprofile(profiler)
    try:
        ranking._superseded_below_successor([dict(r) for r in rows200])
    finally:
        sys.setprofile(None)
    return calls[0], sum(counts.values()), counts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=20_000)
    ap.add_argument("--width", type=int, default=30_000)
    args = ap.parse_args()

    print(f"differential: {args.pages} seeded random pages")
    started = time.perf_counter()
    mismatches, with_pl = differential(args.pages)
    print(f"  mismatches={mismatches} (pages with page_limit={with_pl}) "
          f"in {time.perf_counter() - started:.1f}s")
    assert mismatches == 0, "the tagged placement is NOT order-identical"

    print(f"\ncost at the widest reachable pool (n={args.width}), via StateRanker.rerank:")
    for shape, elapsed, resolved in timings(args.width):
        flag = "ok" if resolved else "NOT RESOLVED"
        print(f"  {shape:<10} {elapsed:7.3f}s  {flag}  (bound 10s)")
        assert resolved, shape
        assert elapsed < 10.0, (shape, elapsed)

    row_id_calls, watched, counts = work_bounds()
    print("\ndeterministic work bounds (n=100 / n=200):")
    print(f"  _row_id calls: {row_id_calls} (bound 3n = 300; shipped was 19 801)")
    print(f"  positional calls: {watched} {counts} (bound 5; shipped was 995)")
    assert row_id_calls <= 300, row_id_calls
    assert watched <= 5, counts
    print("\nALL CLAIMS HOLD")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
