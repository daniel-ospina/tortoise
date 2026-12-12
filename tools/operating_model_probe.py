"""Operating-model probe: does extraction produce the pack's KINDS, CONNECTED? (#14936)

THE END GOAL, stated as a measurement
-------------------------------------
The point of this epic is not "did the summary keep a sentence". It is: **does
extraction produce the right operating model — entities connected per the
installed packs' business logic — from a business document?** A point with no
entity and no relation is a fact in a list, not an operating model.

So this probe measures three things per gold row, not one:
  1. KIND    — was an item emitted whose kind matches the row's declared kind
               (`agent-ops:rule`, `venture:actionItem`, …)? The ladder's 6th
               column is that annotation, so the gold already carries it.
  2. CONTENT — does that item's text match the row (content-word overlap)?
  3. LINKED  — does the emitted item carry entities (`slots`/`about_entities`)
               or participate in a relation/operator? An unlinked item is not
               connected business logic.

ARMS
----
  narrative — S2 over the S1 story (what ships today)
  raw       — S2 over the source split into bounded pieces, all of them
              (the owner's ruling: piece it, discard nothing)

Both arms run the SAME model, the SAME master list and the SAME gold, so the
difference is attributable to the input shape.

WHY IT SEARCHES EVERY BUCKET, AND RESOLVES THE KIND (#15960)
-----------------------------------------------------------
Three instrument defects made the acceptance number structurally unreachable —
a measurement that cannot report success is not a measurement:

  1. **`kind_match` was an exact string comparison** between a declared kind and
     the ladder's RAW cell. The ladder writes its kinds backticked
     (`` `agent-ops:rule` ``) and, on 28 rows, under a namespace it does not own
     (`core:rule`, `core:statement`), while an emission never carries a backtick.
     No emission could ever equal that cell, so the score was `0` BY
     CONSTRUCTION. The gold and the emission are now both RESOLVED against the
     master vocabulary with `kind_oracle.resolve_kind` — the same resolver, and
     the same `kind_menu`/`kind_index`/`UNRATED_KINDS`, that `tools/kind_oracle.py`
     uses — so a spelling that names exactly one declared kind is scored as that
     kind, and a spelling that names none (`core:observation`) or two is reported
     as the vocabulary question it is rather than as a model miss.
  2. **It searched `points` only.** Every Point carries `pointKind:
     "statement"`, while the typed Objects the packs declare (`agent-ops:rule`,
     `core:target`, `dev:bug`) are emitted into `entities` and the typed Events
     (`core:decision`, `core:friction`, `core:experiment`) into `events`. Two
     thirds of the operating model were invisible to the scorer — both as a
     content match and as a kind match. `BUCKETS` is now the three of them, and
     each result records WHICH bucket matched.
  3. **The `raw` arm dropped `relations`**, and `_is_linked()` only looked at
     `about_entities`/`slots`. A row recovered as a connected entity-plus-edge
     scored as unlinked because the edge had been discarded before scoring, and
     an item that participates in an operator (the other half of the operating
     model) was never recognised. `relations` is preserved by the merge, and
     `_is_linked()` reads relation and operator participation too.

WHAT IT DOES NOT DO
-------------------
- It does not assert the pack's business logic is *correct*, only whether the
  emitted graph is connected and typed the way the pack's kinds describe.
- It does not grade relation *semantics* (does `supports` mean what the operator
  says); that needs the typed-edge vocabulary and is a later stage.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — this repo pins 3.12, and a
# 3.11+/3.12-only construct reached through them would fail first with an UNATTRIBUTED
# error, which reads as "this tool is broken" (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/operating_model_probe.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/operating_model_probe.py --help`"
    )

import argparse
import collections
import json
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "tools"))

import kind_oracle as oracle  # noqa: E402
import s1_survival as S  # noqa: E402

#: Every bucket an operating-model row can be emitted into:
#: ``(label, key, text fields, kind fields)``.
#:
#: The label is what a result records as the bucket that MATCHED, so a reader can
#: see whether a row landed as a claim, a typed Object or a typed Event — the
#: three shapes the packs describe, and the three the pre-#15960 scorer could not
#: distinguish because it only looked at the first.
#:
#: The TEXT fields are JOINED before scoring rather than picked one at a time: an
#: Object's evidence is usually its `name` plus a `description`/`rationale`, so
#: scoring only the name under-matches a full ladder sentence spanning both, and
#: scoring only `content` made a typed Object — which carries no `content` at all
#: — unmatchable. The KIND fields are read in order: the graph's stored spellings
#: (`objectKind`/`subjectKind`) first, then the emission's own `kind`.
BUCKETS = (
    ("point", "points", ("content", "name"), ("pointKind", "kind")),
    ("entity", "entities", ("name", "content", "description", "rationale", "summary"),
     ("objectKind", "subjectKind", "kind")),
    ("event", "events", ("content", "name", "description", "summary"),
     ("eventKind", "kind")),
)

#: The field names that name an endpoint of an ENTITY↔ENTITY relation
#: (`OUTPUT_CONTRACT["relations"]`: `src`/`dst` are entity names). Walked at any
#: depth, because a nested edge carries the same keys.
RELATION_ENDPOINT_KEYS = frozenset({"src", "dst", "from", "to", "source", "target"})

#: The field names that name an endpoint of an OPERATOR (`src`/`dst`, plus the
#: legacy/alternative `premises`/`conclusion`/`targets` shapes). An operator's
#: endpoints resolve against emitted POINTS/EVENTS, which is why a point whose
#: content appears here is connected.
OPERATOR_ENDPOINT_KEYS = frozenset({"src", "dst", "premises", "conclusion", "targets"})


def _as_dicts(value) -> list[dict]:
    """A section as a list of mappings, tolerating both list and id-keyed dict."""
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, (list, tuple)):
        return []
    return [v for v in value if isinstance(v, dict)]


def _walk_names(value, into: set[str]) -> None:
    """Every non-empty string spellable inside ``value``, folded for comparison."""
    if isinstance(value, str):
        v = value.strip().casefold()
        if v:
            into.add(v)
    elif isinstance(value, dict):
        for v in value.values():
            _walk_names(v, into)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _walk_names(v, into)


def _walk_endpoints(value, keys: frozenset[str], into: set[str]) -> None:
    """Collect only the strings UNDER ``keys``, descending through nested edges.

    Descending on the key name rather than on every value is what keeps
    `op_type: "IMPL"` out of the endpoint set — otherwise a row could appear
    "linked" to an operator merely because its name happened to be a verb.
    """
    if isinstance(value, dict):
        for k, v in value.items():
            if k in keys:
                _walk_names(v, into)
            elif isinstance(v, (dict, list, tuple)):
                _walk_endpoints(v, keys, into)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _walk_endpoints(v, keys, into)


def _endpoints(section, keys: frozenset[str]) -> set[str]:
    """The folded endpoint spellings a relations/operators section names."""
    out: set[str] = set()
    _walk_endpoints(_as_dicts(section), keys, out)
    return out


def _identities(item: dict) -> set[str]:
    """The spellings a relation/operator may use to NAME this item.

    `name` for an entity, `content` for a point/event (which is what an
    operator's endpoints resolve against), and `id` when the list is id-keyed.
    """
    out: set[str] = set()
    for key in ("id", "name", "content"):
        v = item.get(key)
        if isinstance(v, str) and v.strip():
            out.add(v.strip().casefold())
    return out


def _is_linked(p: dict, relations: set[str] | None = None,
               operators: set[str] | None = None) -> bool:
    """Is this item connected to the rest of the emitted operating model?

    Four ways, any of which is connectivity:

    * ``about_entities`` — the claim is about named entities;
    * ``slots`` — subject/object/event participants are filled;
    * participation in ``relations`` — an entity that is an endpoint of an
      emitted entity↔entity edge;
    * participation in ``operators`` — a point/event named by an IMPL/NAND/
      coherence edge, which is how the graph carries inference.

    ``relations``/``operators`` are passed in pre-collected by :func:`score` so
    the whole section is walked once rather than once per row.
    """
    if p.get("about_entities"):
        return True
    slots = p.get("slots") or {}
    if isinstance(slots, dict) and any(slots.get(k) for k in ("subject", "object", "event")):
        return True
    ids = _identities(p)
    if not ids:
        return False
    return bool(ids & (relations or set()) or ids & (operators or set()))


def _emitted_kind(item: dict, fields: tuple[str, ...]) -> str:
    """The item's OWN declared kind, read from the bucket's kind field(s)."""
    for field in fields:
        v = item.get(field)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _candidates(embed_list: dict) -> list[tuple[str, dict, str, tuple[str, ...]]]:
    """Every emitted operating-model item, with the label of its bucket and its text."""
    out: list[tuple[str, dict, str, tuple[str, ...]]] = []
    for label, key, text_fields, kind_fields in BUCKETS:
        for item in _as_dicts(embed_list.get(key) or []):
            text = " ".join(
                str(item[f]) for f in text_fields
                if isinstance(item.get(f), str) and item[f].strip()
            )
            if text.strip():
                out.append((label, item, text, kind_fields))
    return out


def _resolve_gold(row: dict, menu: dict[str, str],
                  index: dict[str, list[str]]) -> tuple[str, str | None, str]:
    """``(cleaned spelling, resolved declared key, how)`` for a ladder row's kind.

    The ladder cell is written backticked (`` `agent-ops:rule` ``), so it is
    CLEANED before anything else — comparing an emission to the raw cell is what
    made ``kind_match`` structurally zero. An em dash (or an empty cell) is
    ``unrated``: neither a match nor a miss.
    """
    spelling = oracle.clean(row.get("kind") or "")
    if not spelling or spelling in oracle.UNRATED_KINDS:
        return spelling, None, "unrated"
    key, how = oracle.resolve_kind(spelling, menu, index)
    return spelling, key, how


def _population(gold_key: str | None, gold_how: str) -> str:
    """Which denominator a row belongs to — only ``choosable`` can be a miss."""
    if gold_how == "unrated":
        return "unrated"
    if gold_key is not None:
        return "choosable"
    return "ambiguous" if gold_how == "ambiguous" else "oov"


def _default_menu() -> dict[str, str]:
    import tortoise.extractor_v2 as v2

    return oracle.kind_menu(v2.build_master_list())


def score(rows: list[dict], embed_list: dict, threshold: float,
          menu: dict[str, str] | None = None) -> dict:
    """Score the gold rows against ONE arm's emit list.

    ``menu`` is the declared claim-kind vocabulary (`kind_oracle.kind_menu`); it
    defaults to the live master list so the tool needs nothing passed in.
    """
    if menu is None:
        menu = _default_menu()
    index = oracle.kind_index(menu)
    candidates = _candidates(embed_list)
    relations = _endpoints(embed_list.get("relations"), RELATION_ENDPOINT_KEYS)
    operators = _endpoints(embed_list.get("operators"), OPERATOR_ENDPOINT_KEYS)

    results = []
    for r in rows:
        best: tuple[str, dict, tuple[str, ...]] | None = None
        best_ratio = 0.0
        for label, item, text, kind_fields in candidates:
            ratio = S.overlap_ratio(r["text"], set(S.content_words(text)))
            if ratio > best_ratio:
                best, best_ratio = (label, item, kind_fields), ratio
        matched = best is not None and best_ratio >= threshold

        spelling, gold_key, gold_how = _resolve_gold(r, menu, index)
        population = _population(gold_key, gold_how)

        bucket, emitted_kind, emitted_key = "", "", None
        if matched:
            bucket, item, kind_fields = best
            emitted_kind = _emitted_kind(item, kind_fields)
            emitted_key = oracle.resolve_kind(emitted_kind, menu, index)[0] if emitted_kind else None

        results.append(
            {
                "id": r["id"],
                "lane": r["lane"],
                "gold_kind": spelling,
                "gold_resolved_to": gold_key,
                "gold_resolution": gold_how,
                "population": population,
                "choosable": population == "choosable",
                "matched": matched,
                "overlap": round(best_ratio, 4),
                "bucket": bucket if matched else "",
                "kind_match": bool(matched and gold_key is not None and emitted_key == gold_key),
                "linked": bool(matched and _is_linked(best[1], relations, operators)),
                "emitted_kind": emitted_kind if matched else "",
                "emitted_resolved_to": emitted_key if matched else None,
            }
        )

    gated = [x for x in results if x["lane"] in S.GATED_LANES]

    def agg(sel: list[dict]) -> dict:
        choosable = [x for x in sel if x["choosable"]]
        buckets = collections.Counter(x["bucket"] for x in sel if x["matched"])
        return {
            "total": len(sel),
            "choosable": len(choosable),
            "unrated": sum(1 for x in sel if x["population"] == "unrated"),
            "oov": sum(1 for x in sel if x["population"] == "oov"),
            "ambiguous": sum(1 for x in sel if x["population"] == "ambiguous"),
            "matched": sum(1 for x in sel if x["matched"]),
            "matched_by_bucket": {label: buckets.get(label, 0) for label, *_ in BUCKETS},
            "kind_match": sum(1 for x in sel if x["kind_match"]),
            "kind_match_choosable": sum(1 for x in choosable if x["kind_match"]),
            "linked": sum(1 for x in sel if x["linked"]),
            "matched_and_linked": sum(1 for x in sel if x["matched"] and x["linked"]),
        }

    oov_gold = collections.Counter(x["gold_kind"] for x in results if x["population"] == "oov")
    ambiguous_gold = collections.Counter(
        x["gold_kind"] for x in results if x["population"] == "ambiguous")
    return {
        "threshold": threshold,
        "emitted_points": len(_as_dicts(embed_list.get("points") or [])),
        "emitted_entities": len(_as_dicts(embed_list.get("entities") or [])),
        "emitted_events": len(_as_dicts(embed_list.get("events") or [])),
        "emitted_relations": len(_as_dicts(embed_list.get("relations") or [])),
        "emitted_operators": len(_as_dicts(embed_list.get("operators") or [])),
        "oov_gold_kinds": dict(sorted(oov_gold.items())),
        "ambiguous_gold_kinds": dict(sorted(ambiguous_gold.items())),
        "gated": agg(gated),
        "all": agg(results),
        "items": results,
    }


def render(arm: str, res: dict, label: str) -> str:
    g, a = res["gated"], res["all"]
    lines = [
        f"# Operating-model probe — {label} — **{arm}**",
        "",
        f"- emitted: **{res['emitted_points']}** points, **{res['emitted_entities']}** entities, "
        f"**{res['emitted_events']}** events, **{res['emitted_relations']}** relations, "
        f"**{res['emitted_operators']}** operators",
        f"- match threshold: {res['threshold']} content-word overlap",
        f"- kind populations (all rows): **{a['choosable']}** choosable · "
        f"{a['unrated']} unrated · {a['oov']} out-of-vocabulary · {a['ambiguous']} ambiguous "
        f"— only a *choosable* row can be a model miss",
        "",
        "| population | rows | choosable | matched | kind match | kind match (choosable) "
        "| linked | matched **and** linked |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, sel in (("A/B (gated)", g), ("all", a)):
        lines.append(
            f"| {name} | {sel['total']} | {sel['choosable']} | {sel['matched']} | "
            f"{sel['kind_match']} | **{sel['kind_match_choosable']}** | {sel['linked']} | "
            f"**{sel['matched_and_linked']}** |"
        )
    lines += [
        "",
        "matched rows by bucket (point / entity / event): gated "
        + " / ".join(str(g["matched_by_bucket"][k]) for k, *_ in BUCKETS)
        + " · all "
        + " / ".join(str(a["matched_by_bucket"][k]) for k, *_ in BUCKETS),
    ]
    if res["oov_gold_kinds"]:
        lines.append(
            "- out-of-vocabulary gold kinds (undeclared ladder labels — a vocabulary "
            f"question, NOT a model miss): `{res['oov_gold_kinds']}`"
        )
    if res["ambiguous_gold_kinds"]:
        lines.append(
            "- ambiguous gold kinds (two declared kinds share the word — NOT a model "
            f"miss): `{res['ambiguous_gold_kinds']}`"
        )
    lines += [
        "",
        "**`matched and linked` is the end-goal number**: the row was recovered AND carried "
        "entities/relations/operators, i.e. it is connected operating model rather than a bare fact.",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ladder", required=True, type=Path)
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--only-doc", required=True)
    ap.add_argument("--threshold", type=float, default=S.DEFAULT_THRESHOLD)
    ap.add_argument("--arms", default="narrative,raw")
    ap.add_argument("--piece-chars", type=int, default=6000,
                    help="length bound for the raw arm (chunk_transcript counts EDUs, not chars)")
    ap.add_argument("--out-dir", type=Path, default=_REPO / ".worktree-report" / "om-probe")
    args = ap.parse_args(argv)

    import tortoise.extractor_v2 as v2

    rows = [r for r in S.parse_ladder(args.ladder) if r["doc"] == args.only_doc]
    if not rows:
        raise SystemExit(f"no ladder rows belong to {args.only_doc}")
    master = v2.build_master_list()
    menu = oracle.kind_menu(master)
    model = S._provider_model()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    results = {}

    for arm in args.arms.split(","):
        print(f"\n=== arm: {arm} ===", file=sys.stderr)
        edus = v2._edus_from_conversation([{"role": "user", "content": args.source.read_text()}])
        if arm == "narrative":
            stories = [v2.run_s1(model, "\n".join(e["text"] for e in c), master=master)
                       for c in v2.chunk_transcript(edus)]
            story = v2.compile_stories(stories)
            embed = v2.run_s2(model, story, master, edus=edus)
        elif arm == "raw":
            # piece it, map EVERY piece, merge the emit lists (owner ruling:
            # discard no portion for length)
            # ⚠️ chunk_transcript counts EDUs, and a document ingested as ONE user
            # turn is ONE EDU -- so it does not split a document at all (measured:
            # an 81,145-char piece went to S2 and its output truncated at 32k
            # tokens). Pieces must be LENGTH-bounded, which is the owner's ruling.
            # ⛔ `relations` MUST be in this dict (#15960): a section the merge does
            # not name is a section every piece silently drops, and the probe then
            # scores an arm whose edges were thrown away before scoring.
            merged: dict[str, list] = {
                "entities": [], "events": [], "points": [], "relations": [], "operators": [],
            }
            full = "\n".join(e["text"] for e in edus)
            size = args.piece_chars
            pieces = [full[i:i + size] for i in range(0, len(full), size)]
            for i, text in enumerate(pieces, 1):
                chunk = [{"index": 0, "role": "user", "text": text}]
                print(f"  raw piece {i}: {len(text)} chars", file=sys.stderr)
                out = v2.run_s2(model, text, master, edus=chunk)
                for k in merged:
                    merged[k].extend(_as_dicts(out.get(k)))
            embed = merged
        else:
            raise SystemExit(f"unknown arm {arm}")

        res = score(rows, embed, args.threshold, menu=menu)
        res["arm"] = arm
        results[arm] = res
        (args.out_dir / f"{arm}.json").write_text(json.dumps(res, indent=2) + "\n")
        print(render(arm, res, args.source.name))

    (args.out_dir / "probe.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"\nartifacts: {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
