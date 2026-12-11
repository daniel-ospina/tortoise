"""How aggressive is compile_stories' cross-chunk dedup on real business prose?

Zero model calls: it applies the SHIPPED functions (`_split_sentences`,
`_norm_sent`, `_overlap_ratio`, `compile_stories`) to real documents and counts
what the dedup would delete. This matters because compile_stories keeps only the
EARLIEST articulation of a sentence whose token overlap with any earlier sentence
is >= 0.85 -- so a rule restated later with a DIFFERENT value can be dropped and
the stale value survives.
"""

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level 3.11+-only import would
# fail first (D9 shape). Must be the FIRST statement after the docstring and `__future__`, and
# `tests/test_entry_point_python_guard.py` derives its corpus from `tools/*.py`, so a new tool
# without this guard reds a test in `main` the moment it is staged. This tool landed (#14936/#15666)
# without it and has been reddening `test (b)` since.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/measure_stitch_dedup.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/measure_stitch_dedup.py`"
    )

sys.path.insert(0, ".")
from tortoise.extractor_v2 import (
    _norm_sent,
    _overlap_ratio,
    _split_sentences,
)

DOCS = [
    "product/2026-07-10-agent-coordination-layer-plan.md",
    "docs/plans/2026-11-15-state-lifecycle-and-pipelines.md",
    "docs/architecture/STORAGE-ARCHITECTURE.md",
]

for path in DOCS:
    with open(path) as fh:
        text = fh.read()
    sents = [s for s in _split_sentences(text) if len(set(_norm_sent(s).split())) >= 3]
    seen: list[str] = []
    dropped: list[tuple[str, str, float]] = []
    # window bound: the real code dedups a few hundred SUMMARY sentences, so a
    # 300-sentence window is generous and keeps this measurement tractable
    for s in sents:
        window = seen[-300:]
        hit = next((p for p in window if _overlap_ratio(s, p) >= 0.85), None)
        if hit is None:
            seen.append(s)
        else:
            dropped.append((s, hit, _overlap_ratio(s, hit)))
    compiled = "\n\n".join(seen)
    print(f"\n{path.split('/')[-1]}")
    print(f"  dedup-eligible sentences : {len(sents)}")
    print(f"  dropped as 'duplicate'   : {len(dropped)} ({100*len(dropped)/max(len(sents),1):.1f}%)")
    print(f"  compiled story sentences : {len(_split_sentences(compiled))}")
    # the dangerous class: a sentence dropped against a DIFFERENT NUMBER
    import re
    NUM = re.compile(r"\d[\d,\.]*")
    numeric_conflicts = [
        (d, k, r) for d, k, r in dropped if set(NUM.findall(d)) != set(NUM.findall(k))
    ]
    print(f"  of which the dropped sentence carries a DIFFERENT number than the kept one: "
          f"{len(numeric_conflicts)}")
    for d, k, r in numeric_conflicts[:3]:
        print(f"    - overlap {r:.3f}")
        print(f"      DROPPED: {d[:110]}")
        print(f"      KEPT   : {k[:110]}")
