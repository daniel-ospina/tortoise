#!/usr/bin/env python
"""#14911 — write the NAND ground truth this audit adjudicated into the corpus.

The re-run's ref 13 is a false-positive bar over a population of TWO declared
`paraphrase_pairs`, and it has never resolved: no negative in the corpus survived
"resolved AND undisputed", so a run that minted 50 contradicting operators still
reported "NAND holds". That is the instrument hole.

The fix is not a tighter bar over the same two pairs — it is a population wide
enough to fail. Each tier in `corpus/corpus.json` now declares
`expect.nand_ground_truth`:

  * `roles`   — the statement roles that tier's text can produce, each a list of
                AND-groups of needles (the same discriminator style the corpus
                already uses for `a_any` / `b_any`);
  * `classes` — for every unordered role pair, whether a NAND between them is
                correct (`a` stated alternative, `b` options of one decision) or
                spurious (`c`, with the subtype naming what it actually is);
  * `unmatched_policy` — a pair whose two roles are not both declared is
                UNSCORED and reported, never assumed correct and never assumed
                spurious. `score_tiers.py` carries that rule.

The adjudication is NOT invented here: it is the classification of every NAND
operator the two after runs wrote (131 rows, nothing sampled), in
`docs/evidence/14911-nand-audit/` — `nand-classification.json` holds each row and
the reason it carries.

This module is the ONE writer of that block: `classify_nand.py` holds the authored
roles/matrix, this writes them into the corpus, and `--check` fails if the two
drift, so the audit bundle and the instrument cannot silently disagree.

Usage:
    python sync_corpus_ground_truth.py            # write the block
    python sync_corpus_ground_truth.py --check    # exit 1 if corpus != authored
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parent / "14911-layered-eval" / "corpus" / "corpus.json"

sys.path.insert(0, str(HERE))
import classify_nand as cn  # noqa: E402  (the authored roles + matrix)

UNMATCHED_POLICY = (
    "A pair whose two statements do not both match a declared role is UNSCORED: "
    "reported in nand_operators_unscored and counted in neither the numerator nor the "
    "denominator of nand_precision. Assuming it correct would hide the defect; "
    "assuming it spurious would manufacture one.")


def block_for(tier: str) -> dict | None:
    roles = cn.ROLES.get(tier) or []
    classes = cn.MATRIX.get(tier) or {}
    if not roles and not classes:
        return None
    return {
        "roles": [{"role": role,
                   "all_of": [list(group) for group in groups]}
                  for role, groups in roles],
        "classes": {f"{a}|{b}": {"class": klass,
                                 "class_name": cn.CLASS_LABELS[klass],
                                 "subtype": subtype,
                                 "why": why}
                    for (a, b), (klass, subtype, why) in classes.items()},
        "unmatched_policy": UNMATCHED_POLICY,
        "source": ("docs/evidence/14911-nand-audit/ — the adjudication of every NAND "
                   "operator the #14922 after runs wrote (131 rows, nothing sampled)"),
    }


def build() -> dict:
    corpus = json.loads(CORPUS.read_text())
    changed = 0
    # ⛔ A corpus tier that still CARRIES `nand_ground_truth` while the authored adjudication no
    # longer declares it is DRIFT, not a tier to skip (review of 552f4e6, P2). `block_for()`
    # returns `None` when a tier has no ROLES/MATRIX entry, and skipping it there meant the
    # de-registered tier's block was never compared, never reported, and never removed — so
    # `--check` printed "corpus ground truth matches the authored adjudication" and exited 0 over
    # a block nothing authors any more, while row 24 kept grading that tier against an
    # adjudication whose source is gone. Verified by deleting a tier's ROLES+MATRIX: this file's
    # `--check` stayed at rc 0 with the stale block still in the corpus. The README's claim that
    # "the audit and the instrument cannot disagree" is only true once the orphan is named.
    orphaned = []
    for tier in corpus["tiers"]:
        block = block_for(tier["tier"])
        if block is None:
            if (tier.get("expect") or {}).get("nand_ground_truth") is not None:
                orphaned.append(tier["tier"])
            continue
        expect = tier.setdefault("expect", {})
        if expect.get("nand_ground_truth") != block:
            expect["nand_ground_truth"] = block
            changed += 1
    return {"corpus": corpus, "changed": changed, "orphaned": orphaned}


def main(argv: list[str]) -> int:
    built = build()
    # An orphan is refused in BOTH modes: in `--check` it is drift, and in write mode the only
    # coherent repair is a human decision (re-declare the tier, or drop the block), never a
    # silent deletion of an adjudication. Exiting 0 on either would publish the disagreement.
    if built["orphaned"]:
        print(f"DRIFT — {len(built['orphaned'])} corpus tier(s) carry `expect.nand_ground_truth` "
              f"but have no authored ROLES/MATRIX entry in classify_nand.py: "
              f"{', '.join(built['orphaned'])}", file=sys.stderr)
        print("NOT WRITTEN — re-declare the tier in classify_nand.py, or drop its block by hand",
              file=sys.stderr)
        return 1
    if "--check" in argv:
        if built["changed"]:
            print(f"DRIFT — {built['changed']} tier(s) in {CORPUS} do not match the "
                  f"authored roles/matrix in classify_nand.py", file=sys.stderr)
            return 1
        print("corpus ground truth matches the authored adjudication")
        return 0
    raw = CORPUS.read_text()
    indent = 1 if raw.startswith("{\n \"") else 2
    # ⛔ `ensure_ascii=False`: the corpus is hand-written prose carrying em dashes and §
    # marks, and the default escaping rewrote every one of them as a \u escape — a 1,700-line
    # diff whose real change was ~60 lines. The writer must not reformat text it did not author.
    CORPUS.write_text(json.dumps(built["corpus"], indent=indent, ensure_ascii=False)
                      + ("\n" if raw.endswith("\n") else ""))
    with_gt = sum(1 for t in built["corpus"]["tiers"]
                  if (t.get("expect") or {}).get("nand_ground_truth"))
    print(f"wrote expect.nand_ground_truth for {with_gt} tier(s) "
          f"({built['changed']} changed) into {CORPUS.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
