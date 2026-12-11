"""Per-miss decision list for ontology refinement (#14936).

WHY THIS FORMAT
---------------
A table of 25 misses is unreadable for a judgement call. The owner asked for one
BLOCK per miss, in a fixed order, so each can be ruled on individually:

    missed N:
    - raw data                       (the sentence the gold kind was assigned to)
    - classified as kind             (+ that kind's definition)
    - gold set proposed kind
    - definition of goldset kind
    - similar kinds                  (+ their definitions)
    - what research says             (filled in once the ontology research lands)

Input is the oracle run (`kind_oracle.py`) — the model classified the SOURCE sentence
with the full menu and descriptions, so a miss here is a taxonomy/judgement
disagreement, NOT an extraction loss.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level 3.11+-only import would
# fail first (D9 shape). Must be the FIRST statement after the docstring and `__future__`, and
# `tests/test_entry_point_python_guard.py` derives its corpus from `tools/*.py`, so a new tool
# without this guard reds a test in `main` the moment it is staged. This tool landed (#14936/#15666)
# without it and has been reddening `test (b)` since.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/kind_miss_decisions.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_miss_decisions.py`"
    )

import argparse
import json
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))


def bare(k: str) -> str:
    return re.sub(r"[`'\"]", "", (k or "").strip()).split(":")[-1]


def full_name(short: str, kinds: dict[str, str]) -> str:
    """Map a bare name back to its namespaced declaration."""
    hits = [k for k in kinds if k.split(":")[-1] == short]
    return hits[0] if hits else short


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--oracle", type=Path, default=_REPO / ".worktree-report" / "kind-oracle.json")
    ap.add_argument("--ladder", type=Path, required=True)
    ap.add_argument("--only-doc", default="S1")
    ap.add_argument("--similar", type=int, default=3)
    ap.add_argument("--out", type=Path, default=_REPO / "docs" / "evidence" / "14936" / "kind-miss-decisions.md")
    args = ap.parse_args(argv)

    import s1_survival as S

    import tortoise.extractor_v2 as v2

    master = v2.build_master_list()
    kinds: dict[str, str] = {}
    for grp in ("points", "pack_kinds"):
        for k, d in (master.get(grp) or {}).items():
            if isinstance(d, str):
                kinds[k] = d

    rows = {r["id"]: r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc}
    data = json.loads(args.oracle.read_text())
    misses = [m for m in data["misses"] if m["gold_kind"]]

    out = [
        "# Kind misfiles — one block per miss, for a ruling (#14936)",
        "",
        "**Source:** the oracle run (`kind-oracle.json`) — the model classified the **source sentence itself**, with the",
        "full 48-kind menu and every definition, so each block below is a **taxonomy/judgement disagreement, not an",
        f"extraction loss.** {len(misses)} misses with a gold kind (rows whose gold kind is `—` are excluded: they are a",
        "recall question, not a kind question).",
        "",
        "**How to rule:** for each block, say *gold right* / *model right* / *both defensible* / *neither — the concept is",
        "missing*. A run of \"both defensible\" on the same pair is a **merge or disambiguate** signal.",
        "",
        "---",
        "",
    ]

    for n, m in enumerate(misses, 1):
        row = rows[m["id"]]
        gold_short, got_short = m["gold_kind"], m["assigned"]
        gold_full = full_name(gold_short, kinds)
        got_full = full_name(got_short, kinds)
        gold_def = kinds.get(gold_full, "*(no declaration found)*")
        got_def = kinds.get(got_full, "*(no declaration found)*")

        # kinds with a description close to the GOLD kind's — the confusion set
        # ⚠️ nearest-to-GOLD alone was the wrong list: it surfaced dev:incident/dev:bug
        # for an agent-ops:rule miss -- kinds nobody chose. What the owner needs is the
        # CONFUSION SET: the kinds that compete with EITHER side, which is where a
        # duplicate pair (product-strategy:architecture vs dev:architectureDoc) appears.
        # Vocabulary overlap, not character similarity: difflib on one-line definitions
        # rates unrelated short strings at 0.40+ and drowns the real rival.
        def vocab(s: str) -> set[str]:
            return {w for w in re.findall(r"[a-z][a-z\-]{2,}", (s or "").lower())
                    if w not in {"the", "and", "for", "with", "that", "how", "not", "are", "its"}}

        def jac(a: str, b: str) -> float:
            A, B = vocab(a), vocab(b)
            return len(A & B) / len(A | B) if A and B else 0.0

        sims = sorted(
            (
                (max(jac(gold_def, d), jac(got_def, d)), k, d)
                for k, d in kinds.items()
                if k not in (gold_full, got_full)
            ),
            reverse=True,
        )[: args.similar]

        out += [
            f"## missed {n} — row {m['id']} (lane {row['lane']})",
            "",
            f"- **raw data** — {row['text']}",
            f"- **classified as** — `{got_full}`",
            f"  - *definition:* {got_def}",
            f"- **gold set proposed** — `{gold_full}`",
            f"  - *definition:* {gold_def}",
            "- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):",
        ]
        for r, k, d in sims:
            out.append(f"  - `{k}` (sim {r:.2f}) — {d}")
        out += [
            "- **what research says** — *(pending: the ontology-research lane; this line will carry its verdict on "
            "this pair, or stay empty if it turns out not to earn its place)*",
            "",
            "---",
            "",
        ]

    args.out.parent.mkdir(parents=True, exist_ok=True)
    # ⛔ The block list ends with a `---` separator and the blank line that follows
    # it, which used to leave TWO blank lines at EOF and was a real MD012 finding
    # (#15722). The separator belongs BETWEEN blocks; a trailing one is structure
    # that runs off the end of the document. Strip the tail instead of emitting it.
    while out and not out[-1].strip():
        out.pop()
    if out and out[-1].strip() == "---":
        out.pop()
    while out and not out[-1].strip():
        out.pop()
    args.out.write_text("\n".join(out) + "\n")
    print(f"wrote {args.out} — {len(misses)} blocks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
