"""Oracle kind test: can the model classify the GOLD text, without extraction? (#14936)

WHY THIS IS THE DECISIVE EXPERIMENT
----------------------------------
Every kind measurement so far classified the **extracted point's content** — the
extractor's paraphrase — against a kind that a human assigned while reading the
**source sentence**. That is an instrument mismatch: if the paraphrase drops the cue
that made the kind identifiable, the classifier is being marked wrong for a loss it
did not cause.

This removes the extractor from the loop entirely:
  - input  = the ladder's own item text (the sentence the gold kind was assigned to)
  - menu   = the full kind list WITH descriptions
  - question = which kind?

If this scores high, the classifier and the vocabulary are fine and the loss is in
EXTRACTION (the point does not carry the cue). If it scores like the extracted run,
the kinds themselves — or the gold — are the problem.

No S1, no S2, no repo code path: one batched classification call per arm.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — this repo pins 3.12, and a
# 3.11+/3.12-only construct reached through them would fail first with an UNATTRIBUTED
# error, which reads as "this tool is broken" (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/kind_oracle.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_oracle.py`"
    )

import argparse
import collections
import json
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))

import s1_survival as S  # noqa: E402


def bare(k: str) -> str:
    return re.sub(r"[`'\"]", "", (k or "").strip()).split(":")[-1]


#: Every section ``build_master_list()`` publishes a CLAIM-kind vocabulary in.
#: The oracle asks "can the model name the gold kind for this single remembered
#: item?", so its menu must be the whole vocabulary that question is asked
#: against: a kind the menu omits is a guaranteed miss no matter how good the
#: model is. #15894 measured the cost of reading only two of these sections —
#: `objects`/`events`/`subjects` were left out, and that alone made 41/128 rated
#: ladder rows unmatchable (`core:decision`, `core:target`, `core:plan`).
#:
#: `document_kinds` is deliberately NOT here. #14936's owner ruling — recorded in
#: `docs/evidence/14936/learnings.md` (§"Applied: document kinds out of the claim
#: chooser") and pinned by `tests/test_14936_document_kinds_not_in_claim_menu.py`
#: — keeps document kinds out of the claim chooser because a document kind labels
#: a whole `:Source`, not a remembered item. This tool's prompt is that chooser's
#: question verbatim, so offering one here re-introduces the distractor and lets
#: the oracle attribute the resulting loss to the classifier. What was measured,
#: in the committed baseline run (`docs/evidence/14936/runs/kind-oracle.json`):
#: `dev:architectureDoc` absorbed 5 of 45 assignments and NONE of them was its own
#: gold kind — while the ladder carries no document-kind gold row at all — so its
#: presence here could only ever cost matches. (⛔ The documented 20/45 → 24/45
#: arm belongs to a DIFFERENT variable, `product-strategy:architecture`, and its
#: comparison is control-arm-to-after-arm; `docs/evidence/14936/
#: oracle-component-interface.md` states that the two-variable baseline-to-after
#: pairing is not a comparison. Do not cite that figure for this one.)
KIND_SECTIONS = ("objects", "events", "subjects", "pack_kinds", "points")

#: A ladder row may carry no kind at all (the parser yields the cell verbatim,
#: and an unclassified row is written as an em dash). Those rows are neither a
#: match nor a miss, so they are excluded from the choosable denominator and
#: reported on their own rather than scored as failures.
UNRATED_KINDS = frozenset({"", "—", "–", "-"})


def kind_menu(master: dict, *, drop_duplicates: bool = False) -> dict[str, str]:
    """The classifier candidate menu: the CLAIM-kind buckets of the master list
    (``KIND_SECTIONS`` — deliberately not ``document_kinds``; see the note above).

    Non-string section values are skipped (the sections are ``{kind: description}``
    and a future non-string payload must not become a menu entry).
    """
    menu: dict[str, str] = {}
    for section in KIND_SECTIONS:
        for kind, desc in (master.get(section) or {}).items():
            if isinstance(desc, str):
                menu.setdefault(kind, desc)
    if drop_duplicates:
        # the manifest says dev:issue ≡ pm:issue; offering both makes one row unscoreable
        menu.pop("pm:issue", None)
    return menu


def score_rows(rows: list[dict], got: list[str], menu: dict[str, str]) -> dict:
    """Score the assignments against the gold kinds (no model, no I/O).

    Three populations are reported apart, because conflating them is what made
    #15894 look like a model failure:

    * **unrated** — the ladder carries no kind for the row (``UNRATED_KINDS``);
    * **out-of-vocabulary (oov)** — the gold kind is not in the menu at all, so
      no assignment could ever match it. These are stale ladder labels
      (``observation``, ``hypothesis``, ``rationale``) or a vocabulary gap, and
      they are never reported as misses;
    * **choosable** — the gold kind is a candidate, so a mismatch IS a model miss
      and is what ``kind_match_choosable`` measures.

    ``kind_match_all`` keeps the historical numerator AND denominator (a match is
    the model naming the gold kind, whichever population the row is in), so it is
    comparable to an earlier run; the in-vocabulary reading is the one that
    answers "is the classifier right given the vocabulary it was given?".
    """
    menu_bares = {bare(k) for k in menu}
    items: list[dict] = []
    for r, g in zip(rows, got, strict=True):
        gold = bare(r["kind"])
        said = bare(g)
        unrated = gold in UNRATED_KINDS
        choosable = not unrated and gold in menu_bares
        items.append({
            "id": r["id"], "lane": r["lane"], "gold_kind": gold,
            "assigned": said, "unrated": unrated, "choosable": choosable,
            "match": bool(g) and not unrated and said == gold,
        })

    choosable = [x for x in items if x["choosable"]]
    gated = [x for x in items if x["lane"] in S.GATED_LANES]
    oov = collections.Counter(x["gold_kind"] for x in items
                              if not x["choosable"] and not x["unrated"])
    return {
        "rows": len(items),
        "menu_size": len(menu),
        "unrated_rows": sum(1 for x in items if x["unrated"]),
        "choosable_rows": len(choosable),
        "oov_rows": sum(oov.values()),
        "oov_gold_kinds": dict(sorted(oov.items())),
        "kind_match_all": sum(1 for x in items if x["match"]),
        "kind_match_choosable": sum(1 for x in choosable if x["match"]),
        # the gated lane is split the same way: its denominator used to include the
        # out-of-vocabulary rows, so a perfect model reported a capped number and
        # the gap was unattributed at the point of reading (#15894's own defect,
        # one metric over).
        "gated_total": len(gated),
        "gated_choosable": sum(1 for x in gated if x["choosable"]),
        "kind_match_gated": sum(1 for x in gated if x["match"]),
        "kind_match_gated_choosable": sum(1 for x in gated if x["choosable"] and x["match"]),
        "assigned_counts": dict(collections.Counter(x["assigned"] for x in items)),
        # only in-vocabulary rows can be model MISSES; an oov gold label is a
        # stale ladder spelling, and listing it here would blame the model.
        "misses": [x for x in choosable if not x["match"]],
        "oov_items": [x for x in items if not x["choosable"] and not x["unrated"]],
        "items": items,
    }


def adjudicate(model, texts: list[str], menu: dict[str, str], batch: int = 25,
               max_chars: int = 600) -> list[str]:
    from tortoise.extractor_v2 import _complete_parsed

    kinds_txt = "\n".join(f"- {k}" + (f" — {d}" if d else "") for k, d in sorted(menu.items()))
    system = (
        "You assign a KIND to each memory item. Choose the single best kind for each "
        "item from the KINDS list. Respond with ONE JSON object mapping each item key "
        "to the chosen kind string, exactly as written in the list.\n\nKINDS:\n" + kinds_txt
    )
    out: list[str] = [""] * len(texts)
    for start in range(0, len(texts), batch):
        chunk = texts[start:start + batch]
        payload = {f"i{i}": t[:max_chars] for i, t in enumerate(chunk)}
        user = "ADJUDICATE:\n" + json.dumps(payload, indent=1) + '\n\nReturn {"i0": "kind", ...}'
        try:
            parsed = _complete_parsed(model, system, user, max_tokens=2000, stats={})
        except Exception as exc:
            print(f"  batch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        if isinstance(parsed, dict):
            for i in range(len(chunk)):
                v = parsed.get(f"i{i}")
                if isinstance(v, str):
                    out[start + i] = v
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--only-doc", default="S1",
                    help="score only the rows drawn from this ladder document (S1/S2/S3), "
                         "or ALL for every document")
    ap.add_argument("--max-chars", type=int, default=600,
                    help="how much of the gold sentence the classifier sees")
    ap.add_argument("--drop-duplicates", action="store_true",
                    help="remove kinds the manifest declares equivalent (dev:issue == pm:issue)")
    ap.add_argument("--out", type=Path, default=_REPO / ".worktree-report" / "kind-oracle.json")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    ladder = S.parse_ladder(args.ladder)
    rows = ladder if args.only_doc == "ALL" else [r for r in ladder if r["doc"] == args.only_doc]
    master = v2.build_master_list()
    menu = kind_menu(master, drop_duplicates=args.drop_duplicates)

    model = S._provider_model()
    texts = [r["text"] for r in rows]
    got = adjudicate(model, texts, menu, max_chars=args.max_chars)

    res = score_rows(rows, got, menu)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=2) + "\n")

    print(f"\n# Oracle kind test — the GOLD sentence, no extraction ({args.only_doc})\n")
    print(f"- rows: **{res['rows']}** · menu: {res['menu_size']} kinds"
          f"{' (duplicates removed)' if args.drop_duplicates else ''}")
    print(f"- in-vocabulary rows: **{res['choosable_rows']}/{res['rows']}** "
          f"({res['unrated_rows']} unrated, {res['oov_rows']} out-of-vocabulary)")
    print(f"- **kind matches: {res['kind_match_all']}/{res['rows']}** · "
          f"in-vocabulary **{res['kind_match_choosable']}/{res['choosable_rows']}** · "
          f"gated in-vocabulary **{res['kind_match_gated_choosable']}/{res['gated_choosable']}** "
          f"({res['kind_match_gated']}/{res['gated_total']} over every gated row)")
    print(f"- assigned: `{res['assigned_counts']}`")
    if res["oov_gold_kinds"]:
        print(f"- oov gold kinds (undeclared ladder labels, NOT model misses): "
              f"`{res['oov_gold_kinds']}`")
    print("\nmisses (gold sentence -> what the model said):")
    for m in res["misses"][:12]:
        g = next(r["text"] for r in rows if r["id"] == m["id"])
        print(f"  row {m['id']:>3} gold={m['gold_kind']:<22} said={m['assigned']:<16} | {g[:95]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
