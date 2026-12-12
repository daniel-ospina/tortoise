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

# #5128: refuse a <3.12 interpreter before the imports below — this repo pins 3.12, and a
# 3.11+/3.12-only construct reached through them would fail first with an UNATTRIBUTED
# error, which reads as "this tool is broken" (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/kind_miss_decisions.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/kind_miss_decisions.py --help`"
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


def _unresolved(how: str | None) -> str:
    """Why a spelling names no single declared kind (see `kind_oracle.resolve_kind`).

    ``unrated`` is not a resolution — it is a row whose cell carries no kind at all,
    which `score_rows()` reports as its own population. The consumer must keep the
    same distinction, or it relabels a recall question as a vocabulary gap.
    """
    if how == "unrated":
        return "*(no gold kind — an unrated row, a recall question)*"
    return ("*(ambiguous — two or more declared kinds share this word)*"
            if how == "ambiguous"
            else "*(no declared kind — out of vocabulary)*")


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
    from tools import kind_oracle

    master = v2.build_master_list()

    ladder = S.parse_ladder(args.ladder)
    # `--only-doc ALL` is the oracle's whole-ladder mode; the oracle's `misses`
    # then carry ids from every document, so filtering to one here would KeyError
    # on the first id outside it (an `ALL` run used to be unreadable by its
    # documented consumer, #15894).
    scoped = ladder if args.only_doc == "ALL" else [
        r for r in ladder if r["doc"] == args.only_doc]
    rows = {r["id"]: r for r in scoped}
    data = json.loads(args.oracle.read_text())
    # ONE definition of the menu: the oracle's own construction, so a kind this
    # tool cannot name a definition for is a kind the oracle never offered. But the
    # FLAG is read off the run being READ, not assumed: `--drop-duplicates` removes
    # `pm:issue`, and reproducing the un-deduped menu for a deduped run would
    # re-render an assignment that run resolved to `dev:issue` as "ambiguous". The
    # oracle records its menu size; the size selects the construction.
    kinds = kind_oracle.kind_menu(master)
    deduped = kind_oracle.kind_menu(master, drop_duplicates=True)
    if len(deduped) != len(kinds) and data.get("menu_size") == len(deduped):
        kinds = deduped
    index = kind_oracle.kind_index(kinds)
    # DOCUMENT kinds are declared, just not offered by a CLAIM chooser (#14936). A
    # block that showed one as "no declared kind" would tell the reader the model
    # invented a kind when it reached for a real one — the Source-vs-claim category
    # error the ruling is about, misreported as a vocabulary gap.
    doc_kinds = {k: d for k, d in (master.get("document_kinds") or {}).items()
                 if isinstance(d, str)}
    doc_index = kind_oracle.kind_index(doc_kinds)
    clean = kind_oracle.clean

    def is_unrated(row: dict) -> bool:
        """A ladder row whose kind cell carries no kind at all (`—`)."""
        spelling = clean(row["kind"])
        return not spelling or spelling in kind_oracle.UNRATED_KINDS

    # A RETIRED kind is a third case beside "declared" and "never existed": the
    # registry keeps the old spelling readable (`LEGACY_KIND_ALIASES`), so calling it
    # "no declared kind — out of vocabulary" tells the reader the model invented a
    # kind, one namespace over from the same misreport this fixes for document kinds.
    from tortoise.pack_registry import LEGACY_KIND_ALIASES

    retired: dict[str, str] = {}
    for new_kind, old_kinds in LEGACY_KIND_ALIASES.items():
        for old_kind in old_kinds:
            retired.setdefault(clean(old_kind), new_kind)

    def successor_key(spelling: str, key: str | None) -> str | None:
        """The DECLARED key a retired spelling was replaced by, if it was retired."""
        succ = retired.get(clean(spelling)) or (retired.get(clean(key)) if key else None)
        if not succ:
            return None
        return kind_oracle.resolve_kind(succ, kinds, index)[0]

    def definition(spelling: str, key: str | None, how: str | None) -> str:
        """The declared definition for a resolution, or WHY there is none."""
        if key and key in kinds:
            return kinds[key]
        # name the declared key, not the spelling the model happened to use: the reader is
        # checking a resolution, and `architectureDoc` is only findable as `dev:architectureDoc`.
        doc_key = kind_oracle.resolve_kind(spelling, doc_kinds, doc_index)[0]
        if doc_key:
            return (f"*(a DOCUMENT kind — `{doc_key}` labels a whole `:Source`, so #14936's "
                    "ruling keeps it out of the claim menu. Not a vocabulary gap.)*")
        # the table's successor is a BARE-ish spelling (`component`), which is not a declared
        # key — so resolve it, or the reader is sent to a name that appears nowhere in the
        # vocabulary while `product-strategy:component` does.
        succ_key = successor_key(spelling, key)
        if succ_key:
            # name the RESOLVED key and nothing more: the note is read by a human ruling on
            # the pair, and embedding the successor's whole definition here both bloats the
            # block and (because the note is a similarity input) perturbs the confusion set.
            return (f"*(RETIRED since this run — its declared successor is `{succ_key}`. "
                    "The old spelling stays readable via `LEGACY_KIND_ALIASES`, so this is a "
                    "roster change, not an invented kind.)*")
        return _unresolved(how)

    # The run's OWN miss list is also the SCOPE evidence: its ids are the rows the
    # oracle scored, so a run/flag mismatch is caught here even when the census below
    # could be computed over the narrower scope and silently look consistent.
    stored_misses = [m for m in (data.get("misses") or []) if m.get("gold_kind")]
    # A scope mismatch (an `ALL` oracle read with `--only-doc S1`, or vice versa)
    # used to surface as `KeyError: 47` on a raw id, which names neither the flag
    # nor the file. Refuse with the reason instead.
    unreadable = [m["id"] for m in stored_misses if m["id"] not in rows]
    if unreadable:
        raise SystemExit(
            f"kind_miss_decisions: the oracle JSON covers rows outside --only-doc "
            f"{args.only_doc!r} (first id {unreadable[0]}; {len(unreadable)} of "
            f"{len(stored_misses)} misses). Score and read the same scope: re-run the oracle "
            f"with --only-doc {args.only_doc!r}, or pass --only-doc ALL if it scored "
            f"every document.")

    # The census is COMPUTABLE from the file being read: an oracle JSON carries `items`
    # with every row's own assignment, the ladder is on disk, and `score_rows()` is
    # pure (no model, no I/O). So a run that predates the stored counts is re-split
    # here rather than disclaimed — a re-run is not required, and on a cell with no
    # provider key it is not even possible.
    # ⚠️ The menu the run was SCORED against is NOT recoverable: the pre-#15897
    # instrument built it from `pack_kinds` + `points`, and the JSON records only its
    # SIZE. What follows is that CONSTRUCTION rebuilt from today's roster — the same key
    # set, not the same keys, because the roster moves: measured, the roster at the commit
    # that wrote this JSON holds 46 such keys while today's holds 48 (a swap of
    # `product-strategy:architecture` for `component`/`interface`/`capability`), so the
    # size the guard below actually matches (48) is today's rebuild, not that era's
    # roster. A size match is therefore a COINCIDENCE OF SIZE, never provenance — which
    # is why the block note says "the pre-#15897 menu", not "the menu the run used".
    # It is consulted only to read a BARE spelling today's vocabulary calls ambiguous,
    # which is otherwise unanswerable — `workflow` names one kind there and two here, so
    # the bare record re-reads as "ambiguous" and blames the model for a resolution the
    # run had made (measured: ladder row 32).
    run_menu = {k: d for section in ("pack_kinds", "points")
                for k, d in (master.get(section) or {}).items() if isinstance(d, str)}
    if data.get("menu_size") != len(run_menu):
        run_menu = None
    run_index = kind_oracle.kind_index(run_menu) if run_menu else None
    by_id = {}
    for it in (data.get("items") or []):
        # the SAME precedence the block renderer uses below, or the census and the block
        # disagree about one row: `items[].assigned` is the bare spelling, so re-scoring it
        # can read "ambiguous" where the renderer resolves it — and the block then lists a
        # miss whose two sides are the SAME kind (measured on a pre-#15897 JSON).
        assigned = it.get("assigned_resolved_to")
        if not assigned:
            assigned = it.get("assigned", "")
            if run_menu is not None:
                run_key, _ = kind_oracle.resolve_kind(assigned, run_menu, run_index)
                if run_key:
                    assigned = kind_oracle.resolve_kind(run_key, kinds, index)[0] or assigned
        by_id[it.get("id")] = assigned
    census = None
    if by_id and all(r["id"] in by_id for r in scoped):
        census = kind_oracle.score_rows(
            scoped, [by_id[r["id"]] for r in scoped], kinds)
    elif by_id:
        # ⚠️ The scope guard above walks the RUN's miss list, so it catches an `ALL`
        # oracle read with `--only-doc S1` but NOT the reverse: an S1 run read as ALL
        # has every one of its misses inside the wider scope, so nothing is unreadable
        # — the file's per-row assignments simply do not cover it. That used to fall
        # through to the legacy header, which then told the reader the JSON carries no
        # per-row assignments at all (measured: 45 are present).
        raise SystemExit(
            f"kind_miss_decisions: this oracle JSON's per-row assignments do not cover "
            f"--only-doc {args.only_doc!r} ({len(by_id)} row(s) recorded; "
            f"{sum(1 for r in scoped if r['id'] not in by_id)} of the scope's "
            f"{len(scoped)} unassigned). Score and read the SAME scope: re-run the oracle "
            f"with --only-doc {args.only_doc!r}, or pass the flag it actually scored.")

    # ⛔ ONE POPULATION: the header's census and the blocks below must be the SAME
    # rows. `data["misses"]` is the run's scoring against the menu it RECORDED; the
    # census re-scores those same assignments against the CURRENT vocabulary, so as
    # soon as the roster moves the two disagree and the header counts rows it never
    # renders — a ruling document that withholds misses it just counted.
    # MEASURED on this baseline re-scored against the 48-kind menu it records: the file
    # then holds 9 misses, while the census of the SAME assignments against the current
    # vocabulary finds 14 — so the header counts 14 rows and renders 9 (5 withheld).
    # Unrated rows are rendered too: they are recall questions the owner rules on, not
    # exclusions. Ordered by the ladder, so a roster that has not moved renders the
    # same blocks in the same order as before.
    misses = ([x for x in census["items"]
               if x["unrated"] or (x["choosable"] and not x["match"])]
              if census is not None else stored_misses)

    stored = data if "oov_rows" in data and "unrated_rows" in data else None
    counts = census or stored
    # with a computed census the rendered list may include unrated rows, so the
    # in-vocabulary figure is the census's own `misses`, not the block count
    # the rendered list may include unrated rows, so the in-vocabulary figure is the
    # census's own `misses` (or, on the stored path, the run's misses MINUS the unrated
    # ones) — never the block count, which counted them twice
    n_in_vocab = (len(census["misses"]) if census is not None else
                  sum(1 for m in misses if not is_unrated(rows[m["id"]])))
    if counts is not None:
        # WHICH vocabulary the count describes, said only when it is true: a computed census
        # re-counts these assignments against today's kinds, while `stored` is what the run
        # itself recorded — reporting the second as if it were the first would invent a
        # re-count nobody performed. And when the run was scored against today's own menu,
        # the census IS that run's score, so it must not be disowned.
        if census is None:
            measured = ("the count this run RECORDED — its own menu, not a re-count against "
                        f"today's {len(kinds)} claim kinds")
        elif data.get("menu_size") == len(kinds):
            measured = f"counted against the CURRENT vocabulary ({len(kinds)} claim kinds)"
        else:
            measured = (f"counted against the CURRENT vocabulary ({len(kinds)} claim kinds — the "
                        f"run was scored against the {data.get('menu_size', '?')}-kind menu it "
                        "records, so this is not the run's own score)")
        exclusion = (
            f"{n_in_vocab} in-vocabulary miss{'es' if n_in_vocab != 1 else ''}, {measured}. "
            "Counted apart from those, so every reason stays named: "
            f"{counts['oov_rows']} out-of-vocabulary rows (no declared kind shares the gold's word — a "
            "vocabulary question, not a model one), "
            f"{counts.get('ambiguous_rows', '?')} ambiguous rows (the gold word is declared on two kinds), "
            f"and {counts['unrated_rows']} unrated rows (no gold kind at all, `—` — a recall question)."
        )
    else:
        # only reachable when the JSON carries NEITHER the counts NOR per-row items
        n_unrated = sum(1 for m in misses if is_unrated(rows[m["id"]]))
        n_gold = len(misses) - n_unrated
        exclusion = (
            f"{n_gold} miss{'es' if n_gold != 1 else ''} with a gold kind and {n_unrated} with no gold "
            "kind at all (`—`, a recall question). This oracle JSON carries neither the population "
            "counts nor its per-row assignments, so the in-vocabulary / out-of-vocabulary split cannot "
            "be derived from it — re-run `tools/kind_oracle.py` to get one."
        )

    out = [
        "# Kind misfiles — one block per miss, for a ruling (#14936)",
        "",
        "**Source:** the oracle run (`kind-oracle.json`) — the model classified the **source sentence itself**, with the",
        f"{data.get('menu_size', '?')}-kind menu and every definition. A block whose gold kind is a declared",
        "kind is a **taxonomy/judgement disagreement, not an extraction loss**; a block whose gold is `—` is",
        f"an UNRATED row — a recall question, listed here because it has no kind to rule on. {exclusion}",
        "",
        "**On the similarity numbers:** a kind definition is ONE line, so the values are NOT",
        "comparable across blocks or against a cut-off — read the RANKING inside one block,",
        "where the top entry is the nearest rival in the vocabulary the set was ranked over.",
        "",
        # the run's menu and the vocabulary the definitions come from are two
        # different things once the roster moves: the JSON records the menu it was
        # SCORED against, while the blocks below resolve against today's kinds.
        f"**Definitions and confusion sets are resolved against the CURRENT vocabulary "
        f"({len(kinds)} claim kinds); this run was scored against the {data.get('menu_size', '?')}-kind menu "
        f"it records.** A kind retired since then names its declared successor (the old spelling stays "
        f"readable through `LEGACY_KIND_ALIASES`), and a spelling no kind ever declared says that instead "
        f"— neither borrows a definition from a different kind.",
        "",
        # the run's own key set is NOT recoverable (only its size is recorded), so the one
        # case where a block needs it says which reconstruction it used.
        "**A block may name a kind a BARE recorded spelling stood for**: the pre-#15897 instrument "
        "recorded only the bare word. Where today's vocabulary declares that word on two kinds AND a "
        "rebuild of that instrument's menu (`pack_kinds` + `points`) singles one out, the block names "
        "that key. That rebuild is consulted only because its SIZE equals the menu size the run "
        "RECORDS — not because it reproduces the run's own key set, which has moved since — so such a "
        "line is a reading of the recording, not a resolution the run made. Where the rebuild holds "
        "both spellings, the block reports the ambiguity; where the rebuild is not consulted at all (a "
        "run whose recorded menu size does not match it), the block falls back to today's vocabulary "
        "alone and reports whatever that says — an ambiguity, an out-of-vocabulary note, or a kind "
        "that word uniquely names.",
        "",
        "**How to rule:** for each block, say *gold right* / *model right* / *both defensible* / *neither — the concept is",
        "missing*. A run of \"both defensible\" on the same pair is a **merge or disambiguate** signal.",
        "",
        "---",
        "",
    ]

    for n, m in enumerate(misses, 1):
        row = rows[m["id"]]
        # The RESOLVED declared key is what carries a definition, and resolving beats
        # guessing: the first bare-name hit is order-dependent over 78 kinds
        # (measured: `workflow` maps to `core:workflow` or to
        # `product-strategy:workflow` depending on the dict's order).
        # A JSON written before the split carries no resolved key, so resolve from the
        # ladder row/assignment this document already has rather than fall back to it.
        unrated = is_unrated(row)
        gold_key, gold_how = m.get("gold_resolved_to"), m.get("gold_resolution")
        if unrated:
            gold_key, gold_how = None, "unrated"
        elif gold_key is None:
            gold_key, gold_how = kind_oracle.resolve_kind(row["kind"], kinds, index)
        got_key, got_how = m.get("assigned_resolved_to"), None
        if got_key is None:
            got_key, got_how = kind_oracle.resolve_kind(m["assigned"], kinds, index)
            if got_key is None and run_menu is not None:
                # the run recorded only the bare spelling: resolve it against the pre-#15897
                # CONSTRUCTION rebuilt above (NOT the run's own key set — see the note where
                # it is built), then name the current key that spelling resolves to
                run_key, _ = kind_oracle.resolve_kind(m["assigned"], run_menu, run_index)
                if run_key:
                    got_key, got_how = kind_oracle.resolve_kind(run_key, kinds, index)[0], "run"
        # an unresolved spelling is shown as the ladder/model wrote it, with the REASON
        # it resolves to nothing — better than a definition belonging to another kind
        gold_full = gold_key or clean(row["kind"])
        got_full = got_key or m["assigned"]
        gold_def = definition(row["kind"], gold_key, gold_how)
        got_def = definition(m["assigned"], got_key, got_how)
        # Similarity is measured ONLY on declared definitions. A rendered NOTE is prose
        # this tool wrote, so scoring it ranks every kind that happens to share a template
        # word as a "competing kind" — measured: the unrated note's `kind` scored
        # `core:other` at 0.10 in 12 of 25 blocks, all of them competitors the vocabulary
        # never suggested. When neither side resolves there is no confusion set to compute.
        gold_succ = successor_key(row["kind"], gold_key)
        got_succ = successor_key(m["assigned"], got_key)
        gold_desc = kinds.get(gold_key or "") or ""
        got_desc = kinds.get(got_key or "") or ""
        gold_alias = (("  - *ladder spelling:* `" + clean(row["kind"])
                       + "` — not a declared kind key; resolved to the key above")
                      if gold_how == "alias" else None)
        # the model side needs the same disclosure for a different reason: the run recorded
        # only a bare word that TODAY'S vocabulary declares on two kinds, so the key above
        # is the one the run's own construction resolved it to — not a current-vocabulary
        # resolution, and saying nothing would present it as one.
        got_reresolved = (("  - *run spelling:* `" + clean(m["assigned"])
                           + "` — today's vocabulary declares that word on two kinds; this is the "
                             "key the pre-#15897 menu (see the header) resolves it to")
                          if got_how == "run" else None)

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
                (max(jac(gold_desc, d), jac(got_desc, d)), k, d)
                for k, d in kinds.items()
                if k not in (gold_full, got_full, gold_succ, got_succ)
            ),
            reverse=True,
        )[: args.similar] if (gold_desc or got_desc) else []

        out += [
            f"## missed {n} — row {m['id']} (lane {row['lane']})",
            "",
            f"- **raw data** — {row['text']}",
            f"- **classified as** — `{got_full}`",
            f"  - *definition:* {got_def}",
        ]
        if got_reresolved:
            out.append(got_reresolved)
        out += [
            f"- **gold set proposed** — `{gold_full}`",
            f"  - *definition:* {gold_def}",
        ]
        if gold_alias:
            out.append(gold_alias)
        out += [
            "- **confusion set** (kinds competing with EITHER side, by vocabulary overlap):",
        ]
        if not (gold_desc or got_desc):
            out.append("  - *(neither side resolves to a declared claim kind, so there is no "
                       "vocabulary overlap to rank — see the notes above for why.)*")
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
