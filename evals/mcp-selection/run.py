"""Score `evals/mcp-selection/cases.py`. See this directory's README for what each
transport can and cannot conclude — the short version:

* `--transport scripted` (default) — BM25 over the shipped descriptions. No model, no
  cost. A **deterministic proxy that under-reports in aggregate**, not a selection
  accuracy: it cannot follow a synonym.
* `--transport pi` — a real model, our DESCRIPTIONS pasted into the prompt (no parameter
  schemas), tool names out, every call made with `-nt -nc -ns -ne` in a scratch cwd so it
  sees ONLY that text. The graded number.

    python3 evals/mcp-selection/run.py                    # fast, no cost
    python3 evals/mcp-selection/run.py --transport pi     # graded
    python3 evals/mcp-selection/run.py --check            # self-checks only
    python3 evals/mcp-selection/run.py --json > r.json

⛔ Adds no tool, no resource, no framework: it reads `TOOL_REGISTRY` (as
`evals/mcp-surface/` does) and its only new artifacts are the table and this scorer.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parents[1]))       # repo root, for `tortoise.`
sys.path.insert(0, str(_HERE))                  # sibling `cases`

import cases as C  # noqa: E402

from tortoise.tool_registry import TOOL_REGISTRY  # noqa: E402

CHARS_PER_TOKEN = 4.0
#: The default `--batch`. Named because it is the CLI default AND the size the residual in
#: `_plan()` is stated at; `check()` takes the batch it is given, so do not re-derive the plan
#: from this constant.
DEFAULT_BATCH = 24


def live_descriptions() -> dict[str, str]:
    """The shipped surface, as the agent receives it: name -> description."""
    return {t.name: (t.description or "") for t in TOOL_REGISTRY}


# --- the SHORT variant ---------------------------------------------------------
# Text earns context if omitting it would cause a WRONG TOOL CHOICE or a REFUSED
# CALL. Keep the lead paragraph (what the tool is, its dispatch values, its sibling
# pointer); drop the `⛔` how-to block (routing tables, worked examples, refused knobs)
# and the declared response shape. Deliberately blunt: a door carrying no manual is
# unchanged, so the variant moves only where a manual exists — the honest shape of
# "are the how-to tokens load-bearing for SELECTION".
# ⛔ NOT the final wording: lane E1 owns the authored short descriptions, and
# `--short-file` takes its `{tool: description}` output in place of this projection.
_MANUAL = re.compile(r"\n?\s*⛔")
_RETURN_SHAPE = re.compile(r"\s*Returns \{[^}]*\}")


def shorten(desc: str) -> str:
    head = _MANUAL.split(desc.strip(), maxsplit=1)[0]
    head = _RETURN_SHAPE.sub("", head).replace(". — ", ". ").replace("..", ".")
    return head.strip()


def build_catalogue(variant: str, with_distractors: bool, short: dict[str, str]) -> list[tuple[str, str]]:
    long = live_descriptions()
    # `n in short`, not `short.get(n) or …`: an authored EMPTY description is the extreme of
    # the claim under test ("delete this door's text") and must not fall through silently.
    cat = ([(n, short[n] if n in short else shorten(d)) for n, d in long.items()] if variant == "short"
           else list(long.items()))
    return cat + (list(C.DISTRACTORS) if with_distractors else [])


def _variant_reach(short: dict[str, str] | None = None
                   ) -> tuple[list[tuple[str, str, str]], list[str], int, int]:
    """What the SHORT projection reaches: moved doors, manual-bearing doors, char totals.

    ONE derivation, taken from `build_catalogue` itself, so the self-check and the `--check`
    line cannot disagree about which doors it treats or how much it moves on them.

    ⛔ SCOPE IS THE DOORS THE PROJECTION ACTUALLY RESOLVES, so an authored door is EXCLUDED.
    `build_catalogue` resolves a door through `shorten()` only when `--short-file` does not
    name it, and an authored EMPTY description is the EXTREME OF THE CLAIM UNDER TEST — not a
    projection defect (the same reason the comment above `build_catalogue` uses `n in short`
    rather than `short.get(n) or …`). Scoring an authored door here would refuse a short file
    for making exactly the claim this eval exists to measure (#15595 review cycle 4).
    """
    authored = short or {}
    long_pairs = [(n, d) for n, d in build_catalogue("long", False, {}) if n not in authored]
    short_map = dict(build_catalogue("short", False, authored))
    moved = [(n, d, short_map[n]) for n, d in long_pairs if short_map[n] != d]
    manuals = [n for n, d in long_pairs if _MANUAL.search(d)]
    return moved, manuals, sum(len(d) for _, d, _ in moved), sum(len(s) for _, _, s in moved)


def tokens(text: str) -> int:
    return round(len(text) / CHARS_PER_TOKEN)


# --- transport 1: the deterministic ranker -------------------------------------
_WORD = re.compile(r"[a-z0-9]+")


def _toks(text: str) -> list[str]:
    words = _WORD.findall(text.lower())
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]


def _rank(query: str, catalogue: list[tuple[str, str]]) -> str:
    """BM25 (`k1=1.2`, `b=0.75`) over `name name name + description`.

    The name is repeated because it is part of what a model reads; a server's own
    prefix (`tortoise_`) has near-zero idf, so it separates nothing.
    """
    docs = {n: _toks(n.replace("_", " ")) * 3 + _toks(d) for n, d in catalogue}
    avg = sum(len(v) for v in docs.values()) / max(len(docs), 1)
    df = Counter(w for v in docs.values() for w in set(v))
    best, best_name = -1.0, ""
    for name, doc in docs.items():
        tf = Counter(doc)
        score = sum(math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                    * (tf[t] * 2.2) / (tf[t] + 1.2 * (1 - 0.75 + 0.75 * len(doc) / avg))
                    for t in set(_toks(query)) if t in tf)
        if score > best:
            best, best_name = score, name
    return best_name


# --- transport 2: real model calls ---------------------------------------------
_PROMPT = """You are a tool-selection function. The catalogue below is the COMPLETE set
of tools available for these requests; choose only from it.

CATALOGUE
{catalogue}

REQUESTS
{requests}

For each request, name the single tool that should be called, and the argument(s)
that make it that tool rather than a neighbour. Answer with JSON only — no prose,
no code fence:
{{"answers": [{{"i": <request number>, "tool": "<tool name>", "args": {{...}}}}]}}"""

_PI = ["pi", "-p", "--no-session", "-nt", "-nc", "-ns", "-ne",
       "--system-prompt", "You are a deterministic tool-selection function. JSON only."]


class TransportFailed(RuntimeError):
    """The model call produced no answer. Not a zero score — an unmeasured trial.

    Raising here is load-bearing: an unanswered trial rendered as a miss is
    indistinguishable from a real miss, and this eval's whole output is a defect list.
    """


def _one_call(queries: list[str], catalogue: list[tuple[str, str]], model: str) -> list[dict]:
    prompt = _PROMPT.format(catalogue="\n".join(f"{n} :: {d}" for n, d in catalogue),
                            requests="\n".join(f"{i}. {q}" for i, q in enumerate(queries, 1)))
    last = ""
    for attempt in range(2):
        ask = prompt if attempt == 0 else f"{prompt}\n\nYour previous reply was not valid JSON. Reply with the JSON object only."
        try:
            proc = subprocess.run([*_PI, "--model", model, ask], capture_output=True, text=True,
                                  timeout=900, cwd=tempfile.mkdtemp(prefix="mcp-selection-"))
        except (OSError, subprocess.SubprocessError) as exc:
            # A missing `pi` (a lane with PATH stripped) is the most likely real failure, and it
            # used to escape as a traceback instead of the named refusal below.
            raise TransportFailed(f"the model call could not start: {exc}") from exc
        if proc.returncode != 0:
            raise TransportFailed(f"the model call exited {proc.returncode}: "
                                  f"{(proc.stderr or proc.stdout).strip()[:400]}")
        out = proc.stdout
        body = out[out.find("{"): out.rfind("}") + 1] if "{" in out else ""
        try:
            answers = json.loads(body).get("answers", [])
            if not isinstance(answers, list):
                raise ValueError(f"'answers' is {type(answers).__name__}, not a list")
            return answers
        except (ValueError, AttributeError) as exc:
            last = f"{exc}: {out.strip()[:400]}"
            continue
    raise TransportFailed(f"no parseable JSON after 2 attempts — {last}")


def ask_model(queries: list[str], catalogue: list[tuple[str, str]], model: str,
              batch: int = DEFAULT_BATCH) -> tuple[dict[int, dict], int]:
    """Answer in batches, renumbered per batch and mapped back to the global index.

    Returns `(answers_by_global_index, malformed)`. A malformed answer is COUNTED, never
    dropped: an index that is out of range is how a 0-based reply (a plausible off-by-one)
    disappears entirely and renders as 0% accuracy, and an entry missing `tool` is how a
    schema-drifted reply does the same.
    """
    got: dict[int, dict] = {}
    malformed = 0
    for start in range(0, len(queries), batch):
        chunk = queries[start:start + batch]
        for a in _one_call(chunk, catalogue, model):
            i = a.get("i") if isinstance(a, dict) else None
            # BOTH halves are required. Validating `i` alone accepts a schema-drifted reply —
            # `{"i": 3, "tool_name": ...}` from the function-calling convention every other
            # model speaks — keyed into `got` with no `tool`, which then scores every trial a
            # miss while `answered == expected` lets the completeness leg pass. That is the
            # exact false measurement this guard exists to prevent, one key along.
            tool = a.get("tool") if isinstance(a, dict) else None
            if isinstance(i, int) and 1 <= i <= len(chunk) and isinstance(tool, str) and tool.strip():
                got[start + i] = a
            else:
                malformed += 1
    return got, malformed


# --- scoring -------------------------------------------------------------------
def trials(cases: list[dict]) -> list[tuple[dict, str]]:
    """One trial per WORDING; `arguable` items are excluded (both answers stated in the table)."""
    return [(c, q) for c in cases if not c.get("arguable") for q in c["queries"]]


def score(items: list[tuple[dict, str]], answers: dict[int, dict]) -> dict:
    hits = arg_hits = 0
    misses = []
    for i, (case, query) in enumerate(items, 1):
        got = answers.get(i) or {}
        if got.get("tool") == case["tool"]:
            hits += 1
            want = case.get("args") or {}
            # ⛔ `args` must be an OBJECT. A model that echoes the call as prose or a list
            # (`"args": "limit=10"`) would otherwise satisfy `k in got_args` by SUBSTRING and
            # be credited as an argument hit — inflating the one column that is already a
            # name-recall proxy rather than argument correctness.
            got_args = got.get("args")
            if not isinstance(got_args, dict):
                got_args = {}
            if not want or all(k in got_args for k in want):
                arg_hits += 1
        else:
            misses.append({"query": query, "want": case["tool"], "got": got.get("tool"),
                           "why": case.get("why", "")})
    return {"n": len(items), "hits": hits, "arg_hits": arg_hits, "misses": misses}


def check(batch: int = DEFAULT_BATCH, short: dict[str, str] | None = None) -> list[str]:
    """Self-checks, run on EVERY invocation — no model, no cost.

    `short` is the `--short-file` map (the authored arm), and it SCOPES the projection's arms
    to the doors the projection actually resolves — see `_variant_reach`. Omitted, every door
    is the projection's.

    The scorer check is load-bearing: an instrument that cannot report a miss is not a
    measurement, so the scorer is driven with an answer that picks a sibling.
    """
    bad: list[str] = []
    if batch < 1:
        # `--batch 0` would make the call-plan slice below divide by zero; a refusal names it.
        return [f"--batch must be >= 1 (got {batch}) — a call plan of zero queries is not a plan"]
    live = live_descriptions()
    items = C.EASY + C.CONFUSABLE
    stale = sorted({c["tool"] for c in items} - set(live))
    if stale:
        bad.append(f"labels name tools that are not live: {stale}")
    for c in items:
        if len(c["queries"]) < 2 or len(set(c["queries"])) != len(c["queries"]):
            bad.append(f"{c['tool']}: needs >=2 distinct wordings")
        if not c.get("why"):
            bad.append(f"{c['tool']}: no `why` — nothing states what separates it")
        if not c.get("arguable") and not c.get("args"):
            bad.append(f"{c['tool']}: no discriminating arg")
    names = [n for n, _ in C.DISTRACTORS]
    if len(names) != 30 or len(set(names)) != 30 or set(names) & set(live):
        bad.append(f"distractors must be 30 distinct non-Tortoise names, got {len(names)}")
    if len(C.EASY) < 8 or len(C.CONFUSABLE) < 12:
        bad.append("both bands must be populated — an empty confusable band makes the headline an easy-set accuracy")
    conf = trials(C.CONFUSABLE)
    if score(conf, {i: {"tool": "tortoise_choices"} for i in range(1, len(conf) + 1)})["hits"] >= len(conf):
        bad.append("the scorer reported every case correct — it cannot fail, so it measures nothing")
    labelled = {c["tool"] for c in items}
    unlabelled = sorted(set(live) - labelled)
    if unlabelled:
        bad.append(f"live tools with no labelled case: {unlabelled} — a door nothing asks for is untested")
    # The projection is checked as a PROPERTY of the function, never against a live door's
    # current wording: asserting on `tortoise_search_knowledge`'s text reds every run — including
    # the paid one — on an unrelated copy edit, and a guard keyed to a phrase that is later
    # removed becomes a no-op that passes on a `shorten()` which removes nothing.
    probe = "Lead sentence, stating what the tool is.\n\n\u26d4 DO NOT do the thing.\nReturns {\"ok\": true}"
    if shorten(probe) != "Lead sentence, stating what the tool is.":
        bad.append(f"shorten() did not reduce a synthetic manual to its lead paragraph: {shorten(probe)!r}")
    # ⛔ The three probes below are separate ON PURPOSE: the one above puts `Returns` AFTER the
    # ⛔ block, so `_MANUAL.split` removes it first and `_RETURN_SHAPE` is never exercised there.
    # A guard that cannot fail on a property it claims is not a guard for that property.
    if shorten('Lead. Returns {"ok": true}') != "Lead.":
        bad.append("shorten() kept the declared response shape — the variant measures nothing")
    if "operation=a|b" not in shorten('Lead. operation=a|b. Returns {"ok": 1}'):
        bad.append("shorten() cut a dispatch value (operation=a|b) — the variant is a ruin")
    # ⛔ NON-VACUITY IS MEASURED ON THE DOORS THE VARIANT TREATS, NOT ON THE WHOLE CORPUS
    # (#15595). `shorten()` is a PROVISIONAL projection — its own comment says lane E1 owns the
    # authored short descriptions and `--short-file` supersedes it — so this guard is about the
    # PLACEHOLDER measuring something, not a product decision about the surface.
    # The surviving manual is attributed to the RIGHT constant on each side of #15563:
    # `ROUTING_NOTE` (pre-merge) and `ROUTING_POINTER` (post-merge) both begin with `⛔`.
    # The corpus-wide denominator conflated two different events: "the variant stopped cutting"
    # and "the product got leaner". #15563 moved the how-to out of the descriptions and into
    # `docs/ax/state-question-routing.md` — the very operation `shorten()` performs. ⛔ The door
    # COUNT did not fall: it was 2 manual-bearing doors either side of that merge
    # (`tortoise_search_knowledge` + `tortoise_adjust_relationship`), because `search_knowledge`
    # still carried one (`ROUTING_POINTER`, nee `ROUTING_NOTE`, itself begins with `⛔`). What
    # moved was the manual's SIZE on that one door, and that is what took the ratio with it:
    # removals went 3,784/21,025 = 18.0% (the old guard passed) to 834/17,942 = 4.65% (it reds).
    # A corpus ratio therefore reds MONOTONICALLY as that rewrite reaches more doors, i.e. it
    # forbids the intended direction of travel.
    # Two properties are what the A/B actually needs, and each fails a different way:
    #   * every door carrying a ⛔ manual IS moved — a manual `shorten()` silently stops cutting
    #     is the precise regression this projection exists to catch, and it leaves any ratio
    #     looking healthy because the other doors carry the number;
    #   * the doors it DOES move are moved materially — the same 95% bound, but it is an
    #     AGGREGATE over those doors, not a per-door test: `tortoise_create_entity` keeps 95.5%
    #     and passes only because the two manual doors carry the total (2802/3636 = 77.1%). The
    #     per-door grain belongs to the ⛔ arm above, which is per-door by construction (#15595
    #     review cycle 4).
    # ⛔ THE MANUAL SET IS ITS OWN PRECONDITION, and it is asserted rather than assumed: if
    # `manuals` were ever derived from the SHORTENED text it would be empty by construction
    # (that text has no `⛔` left), so the `uncut` arm could never fire again. That edit is now
    # caught by the arm below (measured: it returns the `vacuously empty` message); before that
    # arm existed it left `check()` returning `[]` (#15595 review cycle 2, re-measured 4).
    # The corpus share is reported by `--check`, never gated: it falls as the surface gets
    # leaner, which is the direction the product chose.
    # ⛔ AND THE WHOLE BLOCK IS SKIPPED WHEN THE PROJECTION RESOLVES NO DOOR — a `--short-file`
    # that authors every door means `build_catalogue` never calls `shorten()`, so the
    # projection's vacuity has no bearing on that run and must not refuse it (measured: a full
    # authored file on a zero-manual surface exited 1 with no table, #15595 review cycle 4).
    # ⛔ BUT THE ARMS MEASURE THE PROJECTION UNSCOPED — over every door `shorten()` can cut, not
    # only the doors this run leaves to it. `shorten()`'s integrity does not depend on which
    # doors `--short-file` authored, and scoping it did real damage: with a PARTIAL file the arms
    # saw only the residual door and reported "no door carries a ⛔ manual" (FALSE — two do, the
    # file just replaced them) plus "barely shrinks (829/868)", sending the reader to edit
    # `shorten()` for a condition their own file created. Scoping is for the reach LINE only
    # (#15595 review cycle 5).
    projection_used = any(n not in (short or {}) for n in live)
    if projection_used:
        moved, manuals, moved_long, moved_short = _variant_reach()
        if not manuals:
            bad.append("no door on the shipped surface carries a ⛔ manual, so the 'left the "
                       "manual in place' arm is vacuously empty — it cannot report a miss and "
                       "therefore measures nothing. ⛔ `check()` gates the whole run, so this "
                       "refuses to PRODUCE a table (the paid transport included), not just one "
                       "column: the projection must be re-anchored on whatever the surface now "
                       "carries")
        uncut = sorted(set(manuals) - {n for n, _, _ in moved})
        if uncut:
            bad.append(f"`shorten()` left the ⛔ manual in place on {uncut} — those doors would "
                       f"be measuring `long` against itself")
        if not moved:
            bad.append("the short variant removes nothing from any door — it would be measuring "
                       "`long` against itself")
        elif not 0 < moved_short < moved_long * 0.95:
            bad.append(f"the short variant barely shrinks the doors it treats "
                       f"({moved_short}/{moved_long}) — it would be measuring `long` against "
                       f"itself")
    # The per-cluster table may neither drop nor double a case.
    listed = sorted(id(c) for cluster in C.CLUSTERS.values() for c in cluster)
    if listed != sorted(id(c) for c in C.CONFUSABLE):
        bad.append("CLUSTERS do not tile CONFUSABLE exactly — the per-cluster table would "
                   "drop or double a case")
    # ⛔ No cluster may sit wholly inside ONE model call, or a per-call effect is read as a
    # cluster effect — the confound that made the concatenated-band table wrong, one level down.
    plan = _plan()
    # ⛔ The plan is graded at the batch the RUN will use, not at the default: `--batch 62`
    # puts all four clusters in ONE call, and a check that reasons about 24 would report the
    # plan fair while the run restored the exact confound this guard exists to refuse.
    calls = [plan[i:i + batch] for i in range(0, len(plan), batch)]
    totals = {n: sum(1 for _, cl, _ in plan if cl == n) for n in C.CLUSTERS}
    for name, total in totals.items():
        widest = max(sum(1 for _, cl, _ in call if cl == name) for call in calls)
        if total and widest == total:
            # ⛔ Name a remedy that CAN work for what the guard actually observed. "Round-robin
            # ACROSS clusters" is a NO-OP wherever this fires on the shipped plan: `_plan()`
            # already deals clusters round-robin, and a batch of 48 still swallows `source`
            # whole — all six of its trials sit below index 48. (Measured index sets, 0-based:
            # write 1 9 17 25 33 41 48 51 54 57 60 61 · find 3 11 19 27 35 43 49 52 55 58 ·
            # relate 5 13 21 29 37 45 50 53 56 59 · source 7 15 23 31 39 47.) Lowering the
            # batch below the cluster's total is the knob that always works.
            bad.append(f"cluster {name!r} sits entirely inside one model call at --batch {batch}"
                       f" — lower --batch below {total} so the round-robin must span calls (and if"
                       f" `_plan()` has concatenated the clusters, re-round-robin it)")
    return bad


def _plan() -> list[tuple[str, str | None, tuple[dict, str]]]:
    """Every trial, tagged with its band and — for a confusable one — its cluster.

    ⛔ INTERLEAVED on purpose. `--batch` defaults to 24 and the easy band is exactly 24
    wordings, so `easy + confusable` would make batch 1 all-easy and every later batch
    all-confusable: every per-call effect (first-call care, a call short of trials) would
    land 1:1 on the band comparison the table reports as two separate columns.

    ⛔ RESIDUAL, measured rather than claimed away: round-robin cannot mix the LAST batch,
    because 24 easy against 38 confusable trials exhausts the easy band first. At the
    default `--batch` the three calls measure 12 easy + 12 confusable, 12 easy + 12
    confusable, and 0 easy + 14 confusable. A call that fails there therefore costs the
    confusable band only. The long↔short comparison (the headline) is unaffected, since
    both arms are batched identically, and a short call is reported by `answered`/`expected`
    and never read as accuracy — which is the guard that matters.

    ⛔ SECOND RESIDUAL, and it is why the guard below is a REFUSAL OF ONE SHAPE and not a
    fairness bound: at the default batch the last call is UNEVEN ACROSS CLUSTERS too, since
    the round-robin deals the same per-cluster order three times and only the first two calls
    consume all four. Measured: call 3 is `write 6, find 4, relate 4, source 0` — so `source`
    has no trials in the call that carries half of `write`'s confusable band, and a single
    bad call would land on `write` at 6/12 weight and on `source` at 0/6. The per-cluster row
    is this eval's delivered finding, so the concentration is stated here and beside the
    table rather than papered over: a cluster at 0 in one call means the first-call/last-call
    effect is spread across clusters, NOT that it is eliminated. Any fairness bound tight
    enough to forbid it (`widest <= ceil(total/n_calls) + 1` gives `6 <= 5` for `write`) would
    refuse the plan this eval actually ships, so the guard refuses the strictly-degenerate
    shape — one cluster wholly inside one call — and the residual is disclosed.

    ⛔ The CONFUSABLE band is round-robined ACROSS CLUSTERS as well as against `easy`, for the
    same reason one level down. Concatenating clusters (write 12, find 10, relate 10, source 6)
    puts the ENTIRE write cluster in call 1 and the ENTIRE source cluster in the last call at
    the default batch — and the per-cluster row is this eval's delivered finding, so a
    first-call/last-call effect of the same ~3-wording magnitude the batch order was shown to
    move would have been read as "the write cluster is undifferentiated". `check()` refuses a
    plan in which any cluster sits wholly inside one call.
    """
    easy: list[tuple[str, str | None, tuple[dict, str]]] = [
        ("easy", None, t) for t in trials(C.EASY)]
    by_cluster = [[("confusable", name, t) for t in trials(cluster)]
                  for name, cluster in C.CLUSTERS.items()]
    conf: list[tuple[str, str | None, tuple[dict, str]]] = [
        group[k] for k in range(max(map(len, by_cluster), default=0))
        for group in by_cluster if k < len(group)]
    out: list[tuple[str, str | None, tuple[dict, str]]] = []
    for k in range(max(len(easy), len(conf))):
        if k < len(easy):
            out.append(easy[k])
        if k < len(conf):
            out.append(conf[k])
    return out


def _answers_for(plan: list[tuple[str, str | None, tuple[dict, str]]],
                 answers: dict[int, dict], keep) -> dict[int, dict]:
    """One subset of the plan, re-numbered onto 1..n so `score` sees a normal trial list."""
    idx = [i for i, entry in enumerate(plan, 1) if keep(entry)]
    return {n: answers[i] for n, i in enumerate(idx, 1) if i in answers}


def run(transport: str, model: str, short: dict[str, str], batch: int) -> dict:
    graded = transport == "pi"
    plan = _plan()
    queries = [q for _, _, (_, q) in plan]
    report: dict = {"transport": transport, "graded": graded,
                    "model": model if graded else None, "batch": batch,
                    "bands": {"easy": len(C.EASY), "confusable": len(C.CONFUSABLE),
                              "easy_wordings": sum(len(c["queries"]) for c in C.EASY),
                              "confusable_wordings": sum(len(c["queries"]) for c in C.CONFUSABLE)},
                    "distractors": len(C.DISTRACTORS), "conditions": {}}
    for variant in ("long", "short"):
        for with_d in (False, True):
            cat = build_catalogue(variant, with_d, short)
            ours = tokens("".join(d for n, d in cat if n.startswith("tortoise_")))
            other = tokens("".join(d for n, d in cat if not n.startswith("tortoise_")))
            if not graded:
                answers, malformed = {i: {"tool": _rank(q, cat)} for i, q in enumerate(queries, 1)}, 0
            else:
                answers, malformed = ask_model(queries, cat, model, batch)
            report["conditions"][f"{variant}{'+distractors' if with_d else ''}"] = {
                "graded": graded,
                "answered": len(answers), "expected": len(queries), "malformed": malformed,
                "tools_offered": len(cat),
                "tokens": {"ours": ours, "others": other,
                           "our_share": round(ours / max(ours + other, 1), 3)},
                "easy": score([t for b, _, t in plan if b == "easy"],
                              _answers_for(plan, answers, lambda e: e[0] == "easy")),
                "confusable": score([t for b, _, t in plan if b == "confusable"],
                                    _answers_for(plan, answers, lambda e: e[0] == "confusable")),
                "clusters": {
                    name: score([t for _, c, t in plan if c == name],
                                _answers_for(plan, answers, lambda e, _n=name: e[1] == _n))
                    for name in C.CLUSTERS},
            }
    return report


def render(report: dict) -> str:
    out = [f"transport: {report['transport']}"
           + (f" ({report['model']})" if report["model"] else
              " — deterministic proxy; under-reports in aggregate and is NOT a selection accuracy"),
           f"items: {report['bands']['easy']} easy + {report['bands']['confusable']} confusable"
           f" ({report['bands']['easy_wordings']} + {report['bands']['confusable_wordings']} wordings)"
           f" · distractors: {report['distractors']} (fixed)", "",
           f"{'condition':22s} {'easy':>9s} {'confusable':>11s} {'args ok':>9s} {'our tok':>8s} {'share':>6s}"]
    for key, b in report["conditions"].items():
        e, c = b["easy"], b["confusable"]
        # ⛔ The scripted transport measures no arguments at all, so a `0/62` there reads as
        # total argument failure instead of "not measured by this ranker".
        args = (f"{'—':^9s}" if not report["graded"]
                else f"{e['arg_hits'] + c['arg_hits']:>4d}/{e['n'] + c['n']:<4d}")
        out.append(f"{key:22s} {e['hits']:>3d}/{e['n']:<5d} {c['hits']:>6d}/{c['n']:<4d}"
                   f" {args} {b['tokens']['ours']:>8d} {b['tokens']['our_share']:>5.0%}")
    out += ["", "A `long` row minus its `+distractors` twin is the tool-load tax.",
            "A `long` row minus its `short` twin is what the description tokens bought.", "",
            "confusable, per cluster (wordings — the band is one number; a cluster collapse is not):",
            f"{'condition':22s} " + " ".join(f"{n:>9s}" for n in C.CLUSTERS)]
    for key, b in report["conditions"].items():
        out.append(f"{key:22s} " + " ".join(
            f"{b['clusters'][n]['hits']:>4d}/{b['clusters'][n]['n']:<4d}" for n in C.CLUSTERS))
    short_ = [k for k, b in report["conditions"].items()
              if b["answered"] < b["expected"] or b["malformed"]]
    if short_:
        # ⛔ NO SCORED TABLE, on either shape. Round 3 measured the misaligned case still
        # printing one (`long 0/24 … 2/38`, `args ok 0/62`) with only an exit code and a line
        # at the foot distinguishing it from a measurement — and a caller that captures
        # stdout quotes the table, not the exit code. A cell short of trials under-reports
        # because the model did not answer, NOT because the surface missed.
        gaps = {k: (b["answered"], b["expected"]) for k, b in report["conditions"].items()}
        bad = {k: b["malformed"] for k, b in report["conditions"].items() if b["malformed"]}
        return "\n".join([
            f"\u26d4 INCOMPLETE — {', '.join(short_)} answered fewer trials than asked, so no "
            "scored table is printed:",
            f"   answered/expected: {gaps}",
            (f"   malformed answers: {bad}" if bad else "   malformed answers: none"),
            "A cell short of trials under-reports because the model did not answer, NOT "
            "because the surface missed. Re-run before quoting anything."])
    seen, misses = set(), []
    for b in report["conditions"].values():
        for band in ("easy", "confusable"):
            for m in b[band]["misses"]:
                if (m["want"], m["got"], m["query"]) not in seen:
                    seen.add((m["want"], m["got"], m["query"]))
                    misses.append(m)
    if misses:
        # A list that states a total and prints a prefix must SAY it is short, or a reader
        # quotes 16 as the count.
        shown = misses[:16]
        more = "" if len(shown) == len(misses) else f", showing the first {len(shown)}"
        out += ["", f"misses ({len(misses)} distinct, deduped across conditions{more}):"]
        out += [f"  want {m['want']:38s} got {m['got']!s:38s} <- {m['query'][:56]}" for m in shown]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--transport", choices=("scripted", "pi"), default="scripted")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="queries per model call")
    ap.add_argument("--short-file", help="{tool: description} replacing the projection rule")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--check", action="store_true", help="run the self-checks only, then exit")
    args = ap.parse_args()
    # ⛔ THE AUTHORED ARM IS LOADED BEFORE THE SELF-CHECKS, not after. `check()` scopes the
    # projection's arms to the doors the projection resolves, so it has to KNOW which doors
    # `--short-file` authored — and an unreadable file is a refusal either way, so validating
    # it here fails closed instead of letting `--check` report OK for a file it never opened.
    try:
        short = json.loads(Path(args.short_file).read_text()) if args.short_file else {}
    except (OSError, ValueError) as exc:
        print(f"--short-file unreadable or not JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(short, dict):
        print("--short-file must hold a {tool: description} object", file=sys.stderr)
        return 2
    unknown = sorted(set(short) - set(live_descriptions()))
    if unknown:
        print(f"--short-file names tools that are not live: {unknown}", file=sys.stderr)
        return 2
    bad = check(args.batch, short)
    if bad:
        print("SELF-CHECK FAILED — the table cannot measure anything until this is fixed:")
        for b in bad:
            print(f"  - {b}")
        return 1
    if args.check:
        # The projection's REACH is printed beside the pass, so a reader can see how much of the
        # surface the long↔short comparison still covers instead of inferring it from a pass.
        # ⛔ It is the PROVISIONAL projection's reach over the doors IT resolves — the ones
        # `--short-file` did not author — and it is labelled that way, so a reader who supplied
        # a file is not told about an arm the run will not use (#15595 review).
        moved, manuals, moved_long, moved_short = _variant_reach(short)
        corpus_pairs = build_catalogue("long", False, {})
        corpus = sum(len(d) for _, d in corpus_pairs)
        projected = len(corpus_pairs) - len(short)
        # ⛔ TWO DIFFERENT RATIOS, so neither is presented as the other. `gated` is what the 95%
        # bound at the materiality arm actually compares (share of the treated doors' chars left);
        # `corpus_share` is the whole-surface figure the comment block says is REPORTED and never
        # gated. An `i.e.` equating them reads as the guard failing its own bar.
        gated = round(moved_short / max(moved_long, 1) * 100, 1)
        corpus_share = round((corpus - moved_long + moved_short) / max(corpus, 1) * 100, 1)
        reach = (
            f"the built-in projection resolves {projected}/{len(corpus_pairs)} doors and moves "
            f"{len(moved)} of them, leaving {moved_short} of those {moved_long} chars "
            f"({gated}% — the ratio the 95% bound compares); {corpus_share}% of the "
            f"{corpus}-char corpus is left, {len(manuals)} door(s) it resolves carrying a "
            f"⛔ manual"
            + (f"; {len(short)} door(s) authored by `--short-file`" if short else ""))
        print(f"self-checks OK — {len(C.EASY)} easy + {len(C.CONFUSABLE)} confusable items, "
              f"{len(C.DISTRACTORS)} fixed distractors, scorer can report a miss; {reach}")
        return 0
    try:
        report = run(args.transport, args.model, short, args.batch)
    except TransportFailed as exc:
        print(f"\u26d4 TRANSPORT FAILED — {exc}\n"
              f"No table was produced. This is not a 0% score: nothing was measured.", file=sys.stderr)
        return 1
    gaps = {k: {"answered": b["answered"], "expected": b["expected"], "malformed": b["malformed"]}
            for k, b in report["conditions"].items()
            if b["answered"] < b["expected"] or b["malformed"]}
    # Self-describing JSON: `--json > r.json` writes the report BEFORE the exit code is decided,
    # so the file must say for itself whether it is a measurement.
    report["complete"] = not gaps
    report["gaps"] = gaps
    print(json.dumps(report, indent=2) if args.json else render(report))
    if gaps:
        print(f"\u26d4 INCOMPLETE — unanswered or unusable trials in {gaps}. This is NOT a score: "
              f"exit is non-zero so no caller can record it as a measurement.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
