"""Ontology audit of the kind menu: duplicates, hypernyms, and merge candidates (#14936).

WHY
---
The owner's framing: duplicate kinds ACROSS packs are intentional (each pack must be
self-sufficient) and must NOT be deleted; near-duplicates should be either MERGED
(with synonyms) or DISAMBIGUATED in the description; and FEWER kinds is better unless
they are genuinely different. One kind (`statement`) is a hypernym offered as a peer,
which is always a defensible answer for any item.

This tool does the mechanical part of that audit — no model calls, no judgement about
which side is right:
  - exact duplicate concepts (same trailing name in two namespaces)
  - near-duplicate descriptions, clustered, with the similarity that joined them
  - the hypernym check (a description that subsumes every other kind)
  - kinds whose description cross-references another kind (declared overlap, in prose)
and emits a table a human can rule on.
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
        f"tools/kind_ontology_audit.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_ontology_audit.py`"
    )

import argparse
import difflib
import itertools
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))

#: description similarity at or above which two kinds are worth a human ruling
NEAR = 0.55


def cell(text: str) -> str:
    r"""Make `text` safe as ONE markdown table cell.

    Two ways a description breaks a table. Only the FIRST is measured; the second
    is reachable but unobserved, and is handled here so it cannot become the next
    finding:

    * MEASURED (#15722): the rows were hard-wrapped across source lines, so the
      artifact carried continuation lines with no leading pipe. All 9 findings sat in
      the hard-wrapped section 6 rows: MD055 x6 and MD056 x3
      (`Expected: 4; Actual: 1` — "Too few cells", on all three continuation lines).
      The MD055 findings come in BOTH pipe directions — a continuation line with no
      pipe at all draws a missing-LEADING finding, and a line that ends without one
      draws a missing-TRAILING finding. ⛔ Do not try to split the 6 by direction in
      prose: the split is the linter's, it moves with the wrap, and a summary of it
      is what was wrong here twice. Re-lint the artifact instead.
    * REACHABLE, NOT OBSERVED: an unescaped `|` in the text splits the cell, which
      is MD056 with TOO MANY cells (the mirror signature — never `Actual: 1`).
      `pack_registry` refuses whitespace and `:` in a kind name but not `|`, and no
      manifest description carries one or a newline today (measured: 48 kinds, 0
      with `|` in the name, 0 with `|` in the description), so nothing exhibits it.
      A BACKSLASH is the same class one step further out: escaping the pipe alone
      turns text that already holds `\|` into `\\|`, which markdown reads as an
      escaped backslash followed by a REAL delimiter — the row splits again. So the
      backslash is doubled FIRST. (Also unobserved: 0 of the 48 descriptions hold a
      backslash.)

    Every cell BUILT FROM DATA goes through here. The section 6 rows and the three
    `(none ...)` fallback rows are pipe-free literals and must stay that way —
    section 6 is the one place a table has already broken, so a `|` added there
    would reintroduce this by hand.
    """
    flat = " ".join((text or "").split())
    # ⛔ Backslash BEFORE pipe: pipe-first turns an existing `\|` into `\\|`, an
    # escaped backslash followed by a live delimiter, and the cell splits.
    return flat.replace("\\", "\\\\").replace("|", "\\|")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--near", type=float, default=NEAR)
    ap.add_argument("--out", type=Path, default=_REPO / "docs" / "evidence" / "14936" / "kind-ontology-audit.md")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    master = v2.build_master_list()
    kinds: dict[str, str] = {}
    for k, d in (master.get("points") or {}).items():
        if isinstance(d, str):
            kinds[k] = d
    for k, d in (master.get("pack_kinds") or {}).items():
        if isinstance(d, str):
            kinds[k] = d

    by_tail: dict[str, list[str]] = {}
    for k in kinds:
        by_tail.setdefault(k.split(":")[-1], []).append(k)
    dup_concepts = {t: ks for t, ks in by_tail.items() if len(ks) > 1}

    pairs = []
    for a, b in itertools.combinations(sorted(kinds), 2):
        r = difflib.SequenceMatcher(None, kinds[a].lower(), kinds[b].lower()).ratio()
        if r >= args.near:
            pairs.append((round(r, 3), a, b))

    # cross-references: a description naming another KIND (declared overlap, in prose)
    tails = {k.split(":")[-1]: k for k in kinds if ":" in k}
    xrefs = []
    for k, d in kinds.items():
        for tail, target in tails.items():
            if target != k and re.search(rf"\b{re.escape(tail)}\b", d, re.I):
                xrefs.append((k, target, d[:110]))

    lines = [
        "# Kind-menu ontology audit (#14936)",
        "",
        f"**{len(kinds)} kinds** declared across the installed packs. This is a mechanical inventory: it names what a",
        "human must rule on. It does not decide.",
        "",
        "## 1. The hypernym problem",
        "",
        "| kind | description | why it always answers |",
        "|---|---|---|",
    ]
    for k, d in kinds.items():
        if re.search(r"durable belief, claim, or proposition|extraction write kind", d, re.I):
            lines.append(
                f"| `{cell(k)}` | {cell(d)} | **true of every extracted item** — so it is always a defensible "
                "answer while the other 47 are only sometimes defensible. Offering a superordinate "
                "class as a peer choice is the ambiguity, not the model. |"
            )

    lines += [
        "",
        "## 2. Same concept, two names (across packs)",
        "",
        "⚠️ The owner's ruling: cross-pack duplication is **intentional** (each pack must be self-sufficient) and is",
        "**not to be deleted**. The question is only whether the two descriptions are consistent, and whether one",
        "should declare the other as a synonym so a classifier is not punished for picking either.",
        "",
        "| concept | kinds | descriptions consistent? |",
        "|---|---|---|",
    ]
    for t, ks in sorted(dup_concepts.items()):
        ds = [f"`{cell(k)}`: {cell(kinds[k][:70])}" for k in sorted(ks)]
        sameish = len({kinds[k].lower().rstrip(".") for k in ks}) == 1
        lines.append(f"| `{cell(t)}` | {'<br>'.join(ds)} | {'identical' if sameish else '**differ — worth aligning**'} |")
    if not dup_concepts:
        lines.append("| — | (none found) | — |")

    lines += [
        "",
        f"## 3. Near-duplicate descriptions (similarity ≥ {args.near})",
        "",
        "Each row is a **human ruling**: merge (with synonyms), or disambiguate the description. Per the owner: if they",
        "are only mildly ambiguous and used similarly, leaving them is acceptable.",
        "",
        "| similarity | kinds |",
        "|---|---|",
    ]
    for r, a, b in sorted(pairs, reverse=True):
        lines.append(f"| {cell(str(r))} | `{cell(a)}` — {cell(kinds[a][:60])} <br> `{cell(b)}` — {cell(kinds[b][:60])} |")
    if not pairs:
        # ⛔ TWO cells, not three: §3's table has two columns (`similarity | kinds`).
        # This row was a copy of §4's THREE-column fallback, so on the first run where
        # the owner's ruling drove the pairs to zero it emitted MD056 (Expected: 2;
        # Actual: 3) — i.e. the generator would have dropped a fresh finding into the
        # required `docs` check at exactly the moment the audit reached its goal (#15722).
        lines.append("| — | (none above threshold) |")

    lines += [
        "",
        "## 4. Kinds whose description names another kind (declared overlap in prose)",
        "",
        "| kind | names | description |",
        "|---|---|---|",
    ]
    for k, target, d in xrefs:
        lines.append(f"| `{cell(k)}` | `{cell(target)}` | {cell(d)} |")
    if not xrefs:
        lines.append("| — | — | (none) |")

    lines += [
        "",
        "## 5. What the schema cannot express today",
        "",
        "- `subclassOf` maps a pack kind to a **core entity type** (Project, WorkItem, Document, Subject, Object,",
        "  Action, Event, Point, Source) — **not to a parent kind**. So \"bug is a kind of incident\" is currently",
        "  **inexpressible**; all three problem kinds are forced to be siblings.",
        "- `synonyms` exists (*\"normalized aliases — deterministic near-miss catch\"*) and is the right field for",
        "  \"these two labels are the same concept\".",
        "- `nearMisses` exists (*\"confusable kinds\"*) but the manifest states the engine does **not** render them into",
        "  the extraction prompt — so a declared confusion is invisible to the model that makes the choice.",
        "",
        "## 6. The rows where the model was RIGHT and the gold was WRONG",
        "",
        "Owner rulings, recorded here because they change the ceiling the eval measures against:",
        "",
        "| row | gold said | model said | owner |",
        "|---|---|---|---|",
        # ⛔ ONE PHYSICAL LINE PER ROW (#15722). These rows were hard-wrapped across
        # three source lines, so every continuation line had no leading pipe and the
        # table lost its columns (MD055/MD056) — the `owner` column, the whole point
        # of the row, was missing from the rendered doc. MD013 (line length) is off
        # in .markdownlint-cli2.jsonc, so a long row is free; a wrapped one is not.
        "| 15 | `core:decision` | `architecture` | **model right** — *\"Routing is rule-based rather than LLM-based, "
        "chosen for determinism…\"* is the **outcome** of a decision, and a decision is an **event of choosing between "
        "options**; here there is no act of choosing, only the result. |",
        "| 1, 2 | `agent-ops:rule` | `architecture` | **model right** — *\"The Coordinator never spawns an agent; it "
        "posts a Slack message…\"* is a structural description. |",
        "",
        "**⇒ At least 3 of the 25 gated \"misses\" are gold errors**, so the measured ceiling (15/25) is an **undercount**",
        "of the model's real accuracy.",
    ]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n")
    print(f"kinds: {len(kinds)} | duplicate concepts: {len(dup_concepts)} | near-pairs ≥{args.near}: {len(pairs)} "
          f"| cross-references: {len(xrefs)}")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
