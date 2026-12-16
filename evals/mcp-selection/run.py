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
import time
from collections import Counter
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parents[1]))       # repo root, for `tortoise.`
sys.path.insert(0, str(_HERE))                  # sibling `cases`

import cases as C  # noqa: E402

from tortoise.tool_registry import TOOL_REGISTRY  # noqa: E402

CHARS_PER_TOKEN = 4.0
#: One space of gutter past the longest condition label. ⛔ The width is DERIVED in `render()`
#: (#15631 review P2), never a constant: a pasted width states arithmetic that the next renamed
#: row invalidates, and the numbers then land under the wrong header.
_LABEL_GUTTER = 1
#: The default `--batch`. Named because it is the CLI default AND the size the residual in
#: `_plan()` is stated at; `check()` takes the batch it is given, so do not re-derive the plan
#: from this constant.
DEFAULT_BATCH = 24


def live_descriptions() -> dict[str, str]:
    """The shipped surface, as the agent receives it: name -> description."""
    return {t.name: (t.description or "") for t in TOOL_REGISTRY}


# --- the SHORT variant ---------------------------------------------------------
# Text earns context if omitting it would cause a WRONG TOOL CHOICE or a REFUSED
# CALL. Keep the identity sentence (what the tool IS) plus any sentence that carries
# a dispatch value; drop the rest, the `⛔` how-to block and the declared response
# shape. Deliberately blunt: a door already reduced to one such sentence is
# unchanged, so the variant moves only where prose exists — the honest shape of
# "are the how-to tokens load-bearing for SELECTION".
#
# ⛔ THE PROJECTION MOVED WITH THE PRODUCT (#15563). It used to be "keep the lead
# paragraph, drop the `⛔` block", which worked only while the shipped surface
# CARRIED manuals: after the trim, 26 of 28 doors have none, so the split removed
# 4.7% of the corpus and the self-check below correctly refused the table as
# `long` measured against itself. The contrast is now the one the trimmed surface
# still supports — everything after the identity sentence — and the guard is NOT
# unchanged: #15595 (`9060ebe661`) replaced the whole-corpus ratio with non-vacuity
# anchored on the doors the variant TREATS, which still refuses to measure a
# projection that stops shrinking. Naming the replacement rather than calling the
# guard unchanged is the #15583 review's P2: the two claims below CANNOT both be
# true, and a comment that says the guard never moved sends the next reader looking
# for the corpus ratio that is no longer there.
#
# ⛔ NOT the final wording: lane E1 owns the authored short descriptions, and
# `--short-file` takes its `{tool: description}` output in place of this projection.
_MANUAL = re.compile(r"\n?\s*⛔")
_RETURN_SHAPE = re.compile(r"\s*Returns \{[^}]*\}")
#: A sentence boundary, minus the abbreviations this prose actually uses — a split
#: after `e.g.` would leave a variant reading `… (e.g.` , which is a ruin.
#:
#: ⛔ THE LOOKBEHIND MUST INCLUDE THE ABBREVIATION'S FINAL DOT (#15563 review, P2 —
#: measured). At a split point the text before the space ends `e.g.`, so `(?<!e\.g)` —
#: satisfied by that trailing `g.` — could NEVER fire: all three guards were dead code,
#: and the shipped corpus really did serve `… runs the other way, i.e. Both are returned
#: …` — the clause behind the abbreviation cut. The probes in `check()` now redden on a
#: regex without the dots, which is the only way a lookbehind can be shown to work.
_SENTENCE = re.compile(r"(?<!e\.g\.)(?<!i\.e\.)(?<!etc\.)(?<=[.!?])\s+")
#: What must SURVIVE a projection: a named argument/value pair (`operation=a|b`,
#: `kind=`, `mode=`, a property filter). A variant that cuts one is a ruin, not a
#: short description — the self-check's probe pins exactly this.
#:
#: ⛔ `name=value` IS ONLY ONE OF THE THREE SPELLINGS THE SHIPPED SURFACE USES (#15563
#: review, P2 — measured). Requiring it dropped `tortoise_search_knowledge` to its
#: identity sentence, losing the whole `mode` enumeration — the one dispatch axis that
#: decides whether to call that door at all — and cost `tortoise_list_knowledge` its
#: `kind` arms and `tortoise_graph_overview` its 15 `section` values. The other two
#: spellings are pinned below.
_DISPATCH_VALUE = re.compile(r"\b[a-z_]+=[^\s,.;)]+")
#: Spelling 2 — an ALTERNATIVE LIST: two or more `|`-separated names, e.g.
#: `section: taxonomy|structure|…`, `type` `(point | entity | operator)`,
#: `file_type`: `auto | agent_session | meeting | doc`.
#:
#: ⛔ NO `.` IN THE NAME CLASSES (#15583 review, P2 — measured): `.` is in the SENTENCE
#: terminator set, so allowing it inside a name made the match swallow the sentence's
#: own final period (`['add | retire | merge.']`), and it made the pattern quadratic on
#: a text with no pipe at all (`'a.'*50_000` took 204 s, because every name start became
#: a valid `\b` that backtracked the whole run). 7 ms on the longest shipped sentence,
#: so it was a shape to fix rather than a live break — but a projection that runs on
#: every door in the corpus must not degrade like that on one description edit. No live
#: value set uses a dotted name, so nothing is lost.
_ALTERNATIVES = re.compile(r"\b[\w`][\w`-]*(?:\s*\|\s*[\w`][\w`-]*)+")
#: Spelling 3 — an ENUMERATION, `name [= (default)] = what it does` repeated per value:
#: `hybrid (default) = meaning-ranked …; full_text = exact …`. TWO OR MORE such pairs in
#: one sentence is an enumeration; a SINGLE pair is prose in this corpus — the one shipped
#: instance is `… unique corpus_name (default = directory basename) …` in
#: `tortoise_index_sources_from_directory`, which is a parenthetical, not a value set.
#:
#: ⛔ `.` IS NOT A NAME CHARACTER HERE EITHER (#15583 review, P2 — measured). The same
#: class that made `_ALTERNATIVES` quadratic lives in this pattern: on `'a.'*20_000` it
#: took 19.6 s, because every `.` re-opens a name start that then has to backtrack to
#: fail on `=`. No shipped enumeration name contains a dot (checked against the whole
#: corpus), so dropping it costs nothing.
_ENUMERATION = re.compile(r"\b[\w`][\w`-]*(?:\s+\([^)]*\))?\s*=\s")


def _carries_a_dispatch_value(sentence: str) -> bool:
    """Does this sentence name a dispatch AXIS — an argument, or its value set?

    ONE predicate for the three spellings above, so `shorten()` and its probes cannot
    disagree about what "carries a dispatch value" means. A sentence that names an
    argument's alternatives is selection material: cutting it removes the reason to
    choose this door over its neighbour, which is the opposite of a short description.
    """
    return bool(_DISPATCH_VALUE.search(sentence)
                or _ALTERNATIVES.search(sentence)
                or len(_ENUMERATION.findall(sentence)) >= 2)


def shorten(desc: str) -> str:
    head = _MANUAL.split(desc.strip(), maxsplit=1)[0]
    head = _RETURN_SHAPE.sub("", head).replace(". — ", ". ").replace("..", ".").strip()
    parts = [p for p in _SENTENCE.split(head) if p.strip()]
    if len(parts) < 2:
        return head
    kept = [parts[0]] + [p for p in parts[1:] if _carries_a_dispatch_value(p)]
    return " ".join(k.strip() for k in kept)


def _merged_catalogue(descs: dict[str, str]) -> list[tuple[str, str]]:
    """Shipped order, each cluster collapsed at its first member — so the 9 unclustered
    doors stay BYTE-IDENTICAL and only the 19 it claims to move are moved."""
    out: list[tuple[str, str]] = []
    placed: set[str] = set()
    for name, desc in live_descriptions().items():
        cluster = C.OPS.get(name, (None, None))[0]
        if cluster is None:
            out.append((name, desc))
        elif cluster not in placed:
            placed.add(cluster)
            out.append((C.CLUSTER_DOORS[cluster], descs[cluster]))
    return out


def build_catalogue(variant: str, with_distractors: bool, short: dict[str, str],
                    surface: str = "shipped") -> list[tuple[str, str]]:
    """`surface="clusters"` is the MERGED projection — ⛔ a projection, never a product
    change: the shipped registry is untouched (#4282)."""
    if surface == "clusters":
        return _merged_catalogue(C.CLUSTER_DESC[variant]) + (list(C.DISTRACTORS) if with_distractors else [])
    long = live_descriptions()
    # `n in short`, not `short.get(n) or …`: an authored EMPTY description is the extreme of
    # the claim under test ("delete this door's text") and must not fall through silently.
    cat = ([(n, short[n] if n in short else shorten(d)) for n, d in long.items()] if variant == "short"
           else list(long.items()))
    return cat + (list(C.DISTRACTORS) if with_distractors else [])


def _variant_reach(short: dict[str, str] | None = None
                   ) -> tuple[list[tuple[str, str, str]], list[str], int, int]:
    """What the SHORT projection reaches: moved doors, manual-bearing doors, char totals.

    ONE derivation, taken from `build_catalogue` itself, so the reach line and the self-check
    share one implementation and cannot DRIFT apart.

    ⛔ A `short` MAP EXCLUDES THE DOORS IT AUTHORS — and that is the REACH LINE's convention,
    not the function's invariant: `check()` passes NO map, so its arms see every door
    `shorten()` can cut (the projection's integrity does not depend on what the file authored —
    scoping them there made a PARTIAL file refuse a projection it had not replaced, #15595).
    The exclusion exists for the reach line, which reports what THIS RUN leaves to the
    projection: `build_catalogue` resolves a door through `shorten()` only when `--short-file`
    does not name it, and an authored EMPTY description is the EXTREME OF THE CLAIM UNDER TEST
    — not a projection defect (the same reason `build_catalogue` uses `n in short` rather than
    `short.get(n) or …`).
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


_OP_HINT = """

WHEN A TOOL TAKES `op`
Some tools take an `op` argument selecting WHICH operation you mean. When yours does, put the
exact op name from its catalogue entry in `args`, as {"args": {"op": "<op name>"}}."""


def _one_call(queries: list[str], catalogue: list[tuple[str, str]], model: str,
              merged: bool = False) -> list[dict]:
    prompt = _PROMPT.format(catalogue="\n".join(f"{n} :: {d}" for n, d in catalogue),
                            requests="\n".join(f"{i}. {q}" for i, q in enumerate(queries, 1)))
    # ⛔ A merged door carries `op` in its SCHEMA; this transport passes prose only, so naming
    # it is the fair analogue — else the op level measures a prompt omission, not the merge.
    if merged:
        prompt += _OP_HINT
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
              batch: int = DEFAULT_BATCH,
              merged: bool = False) -> tuple[dict[int, dict], int, int]:
    """Answer in batches, renumbered per batch and mapped back to the global index.

    Returns `(answers_by_global_index, malformed, abstained)`.

    ⛔ THREE OUTCOMES, not two, and conflating the last two was a measured defect: a model
    that emits `{"i": 8, "tool": null}` has ANSWERED — it declined to choose a door — and that
    is a selection miss the surface must be charged for. Counting it `malformed` dropped it
    from the denominator, so the run came back `60/62` INCOMPLETE and the abstention (both
    `manage_sources` wordings, on the merged surface) vanished from the result. An abstention
    now enters `got` with a null door, so it scores a miss and is COUNTED separately.

    A structurally broken entry is still `malformed` and still counted: an out-of-range index
    is how a 0-based reply disappears, and a MISSING `tool` key is how a schema-drifted reply
    (`{"i": 3, "tool_name": ...}`) vanishes while `answered == expected` hides it. `tool`
    present-and-null is a different event from `tool` absent, and only the latter is drift.

    ⛔ A PRESENT but BLANK `tool` (`""`, `"   "`) is the third case, and it joins `abstained`
    rather than `malformed` ON PURPOSE: it named no door, which is what the abstention counter
    exists to make visible, and routing it to `malformed` would drop it out of `got` — i.e.
    exactly the `60/62` INCOMPLETE trap above, for a garbled reply instead of a refusal. It
    stays in the denominator, scores a miss, and the report labels the bucket for both shapes
    so a reader is not told a blank was a deliberate decline.
    """
    got: dict[int, dict] = {}
    malformed = 0
    for start in range(0, len(queries), batch):
        chunk = queries[start:start + batch]
        for a in _one_call(chunk, catalogue, model, merged):
            i = a.get("i") if isinstance(a, dict) else None
            in_range = isinstance(i, int) and 1 <= i <= len(chunk)
            if not in_range or not isinstance(a, dict) or "tool" not in a:
                malformed += 1
                continue
            tool = a["tool"]
            if tool is None or (isinstance(tool, str) and not tool.strip()):
                a = {"i": i, "tool": None, "args": a.get("args")}
            elif not isinstance(tool, str):
                malformed += 1
                continue
            got[start + i] = a
    # ⛔ COUNTED FROM THE STORED ANSWERS, not incremented while parsing. A reply that names the
    # same index twice overwrites the earlier entry, so a per-entry counter could exceed
    # `expected` (or reach it with every trial answered) — and `_all_abstained()` compares this
    # number against the TRIAL count. Measured: 20 duplicate null entries per batch printed
    # `abstentions: 54` beside a table whose every miss read a real door; a null-then-door reply
    # per index refused a run with `answered/expected: 62/62` in the same message.
    abstained = sum(1 for a in got.values() if a.get("tool") is None)
    return got, malformed, abstained


# --- scoring -------------------------------------------------------------------
def trials(cases: list[dict]) -> list[tuple[dict, str]]:
    """One trial per WORDING; `arguable` items are excluded (both answers stated in the table)."""
    return [(c, q) for c in cases if not c.get("arguable") for q in c["queries"]]


_DOOR_OF = {door: cluster for cluster, door in C.CLUSTER_DOORS.items()}


def _op(answer: dict) -> str | None:
    """The `op` discriminator an answer named, normalised so a `tortoise_` prefix is not a miss."""
    args = answer.get("args")
    op = args.get("op") if isinstance(args, dict) else None
    return op.strip().removeprefix("tortoise_") if isinstance(op, str) and op.strip() else None


def _offered(surface: str) -> set[str]:
    """The door NAMES a surface offers: the merged doors, plus the doors the merge leaves alone.

    `reached()` needs this to tell three events apart that all look like "not a cluster":
    a name NO surface offers (off-catalogue), an abstention (named nothing), and one of the 9
    doors the merge never touches (offered, and scored at the `exact` level).
    """
    live = live_descriptions()
    if surface != "clusters":
        return set(live)
    return set(_DOOR_OF) | (set(live) - set(C.OPS))


def reached(answer: dict, surface: str) -> tuple[str | None, str | None]:
    """What an answer REACHED on the surface it was shown, as `(cluster, op)`.

    ⛔ ONE reading for both surfaces, so the arms are scored on the same axes. ⛔ A name the
    surface does NOT offer is `off-catalogue` in BOTH directions (a member on the merged
    surface, a merged door on `shipped`): crediting either scores a call that would be refused.

    ⛔ `off-catalogue` covers an INVENTED name too, not only the two cross-surface ones. An
    answer that names `tortoise_approve_merge_candidate` — neither live nor retired — used to
    return `(None, None)`, i.e. the same reading as an abstention: the counter under-reported
    it and the miss list described a hallucinated door as "named nothing". The set of names
    the surface really offers is what separates the two, so it is read from the catalogue.
    """
    tool = (answer.get("tool") or "").strip()
    if not tool:
        return None, None
    if surface == "clusters":
        if tool in _DOOR_OF:
            return _DOOR_OF[tool], _op(answer)
        return (None, None) if tool in _offered("clusters") else ("off-catalogue", None)
    if tool in C.OPS:
        return C.OPS[tool]
    return (None, None) if tool in _offered("shipped") else ("off-catalogue", None)


def score(items: list[tuple[dict, str]], answers: dict[int, dict], surface: str = "shipped") -> dict:
    hits = arg_hits = 0
    misses = []
    for i, (case, query) in enumerate(items, 1):
        got = answers.get(i) or {}
        want_tool = case["tool"]
        cluster, op = C.OPS.get(want_tool, (None, None))
        # On a merged surface an exact hit is the right cluster AND op — else every clustered
        # item misses for a surface never offered the member, the unfairness this must not have.
        # ⛔ STRIPPED on both sides, like `reached()`: the raw comparison made the same padded
        # answer a hit at the cluster level and a miss here, which penalised the SHIPPED arm
        # only (a merged clustered trial never takes this branch).
        hit = ((got.get("tool") or "").strip() == want_tool
               if surface == "shipped" or cluster is None
               else reached(got, surface) == (cluster, op))
        if hit:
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
            # ⛔ On a merged surface the SHIPPED member name is off-catalogue there: recording it
            # as `want` told a reader to answer exactly what that surface refuses, and made a
            # right-door/no-op answer read as a wrong door.
            want = f"{cluster}/{op}" if cluster is not None and surface == "clusters" else want_tool
            misses.append({"query": query, "want": want, "got": got.get("tool"),
                           "why": case.get("why", "")})
    return {"n": len(items), "hits": hits, "arg_hits": arg_hits, "misses": misses}


def score_levels(items: list[tuple[dict, str]], answers: dict[int, int] | dict,
                 surface: str, *, with_distractors: bool) -> dict:
    """The three levels the MERGE experiment is decided on — never averaged into one.

    * `cluster` — did it reach the right cluster? The merged door IS the whole cluster, so
      choosing it is correct and must not score a miss.
    * `op` — WITHIN a right cluster, did it name the right op? The cost of merging made
      visible; its denominator is the cluster hits, stated beside it rather than flattered
      by counting only the cases already got right.
    * `exact` — the 9 unclustered doors, unchanged by the surface. A merge that loses accuracy
      HERE has no cluster explanation.

    Read on both surfaces (on `shipped`, `op` is exact-tool accuracy within a cluster and
    `cluster` credits any sibling), so the arms are comparable, not merely adjacent.
    """
    out = {"cluster": {"hits": 0, "n": 0}, "op": {"hits": 0, "n": 0},
           "exact": {"hits": 0, "n": 0}, "off_catalogue": 0, "foreign": 0, "misses": []}
    # ⛔ A NAME THE MODEL WAS HANDED IS NOT A HALLUCINATION — but only WHERE IT WAS HANDED IT.
    # The `+distractors` arm puts 30 foreign tools in the catalogue and says "choose only from
    # it", so a reach for `github_list_issues` there is that arm's whole point. In the paired
    # arm the SAME reply names a door the model never saw, which is the invented case. Keying
    # this on the distractor list alone booked both as `foreign` — the condition split is what
    # separates them, so it is passed in rather than inferred from the name.
    foreign_tools = {n for n, _ in C.DISTRACTORS} if with_distractors else set()
    for i, (case, query) in enumerate(items, 1):
        answer = answers.get(i) or {}
        got_name = (answer.get("tool") or "").strip()
        want_cluster, want_op = C.OPS.get(case["tool"], (None, None))
        got_cluster, got_op = reached(answer, surface)
        if got_cluster == "off-catalogue":
            out["foreign" if got_name in foreign_tools else "off_catalogue"] += 1
        if want_cluster is None:
            out["exact"]["n"] += 1
            # ⛔ STRIPPED, like `reached()`: comparing the raw string here made the same
            # answer a hit at the cluster level and a miss in this column, which penalised the
            # SHIPPED arm only (a merged clustered trial goes through `reached()`).
            if got_name == case["tool"]:
                out["exact"]["hits"] += 1
            continue
        out["cluster"]["n"] += 1
        if got_cluster == want_cluster:
            out["cluster"]["hits"] += 1
            out["op"]["n"] += 1
            out["op"]["hits"] += got_op == want_op
        if got_cluster != want_cluster or got_op != want_op:
            # ⛔ THE NAME IS CARRIED, not discarded: `off-catalogue/None` alone could not say
            # WHICH event it was (a hallucinated door, a reach for an advertised distractor, an
            # untouched door reached for a clustered case), and the two recorded runs were then
            # indistinguishable in this table.
            out["misses"].append({
                "query": query, "want": f"{want_cluster}/{want_op}",
                "got": (f"{got_name} ({got_cluster}/{got_op})" if got_name
                        else f"nothing ({got_cluster}/{got_op})"),
                # ⛔ TAGS THE OP-ONLY MISS. On a merged surface the `op` sub-cell is unmeasurable
                # on the scripted transport (no `args`), and the tool's own note says the CLUSTER
                # level stays measurable there — so a caller must be able to drop the answers
                # that reached the right cluster without scoring them as cluster misses.
                "cluster_ok": got_cluster == want_cluster,
                "why": case.get("why", "")})
    return out


def check(batch: int = DEFAULT_BATCH, short: dict[str, str] | None = None,
          uses_short_projection: bool = True) -> list[str]:
    """Self-checks, run on EVERY invocation — no model, no cost.

    `short` is the `--short-file` map. It is an ON/OFF test only: the three projection arms
    run when the projection resolves at least one door, and are skipped when it resolves none.
    They are NOT scoped to the residual doors — `shorten()`'s integrity does not depend on what
    the file authored (#15595).

    ⛔ `uses_short_projection` is the OTHER scope, and it is not the same question: the arms
    below measure `shorten()` against the LIVE corpus, so they belong to the variants that score
    its output. `--variants clusters` runs `long` / `projected` / `authored` and never calls
    `shorten()` at all, so a corpus edit that removed the last `⛔` manual used to refuse the
    MERGE experiment over a projection it does not use — exit 1 with a remedy naming the wrong
    object. The synthetic `shorten()` property probes further down stay unconditional: they are
    facts about the function, not about this corpus.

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
        # ⛔ NAME THE BAND THAT IS ACTUALLY SHORT. The message used to assert the confusable one
        # unconditionally, so a `cases.py` truncated of its EASY band sent the reader to the band
        # that was intact.
        shrt = [f"{n} ({len(getattr(C, n))}, needs {lo})"
                for n, lo in (("EASY", 8), ("CONFUSABLE", 12)) if len(getattr(C, n)) < lo]
        why = ("; an empty confusable band makes the headline an easy-set accuracy"
               if len(C.CONFUSABLE) < 12 else "")
        bad.append(f"both bands must be populated — short: {', '.join(shrt)}{why}")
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
    # ⛔ THE OTHER TWO SPELLINGS, EACH ITS OWN PROBE (#15563 review, P2 — measured on the
    # shipped corpus). A rule that claims to keep "a sentence that carries a dispatch value"
    # while only recognising `name=value` silently cut `mode selects: hybrid = …; full_text
    # = …` and `section: taxonomy|structure|…` from the very doors the projection exists to
    # compare. Each spelling gets a probe that FAILS when its branch is removed.
    if "a | b | c" not in shorten("Lead. mode selects: a | b | c. Trailing prose with nothing to dispatch."):
        bad.append("shorten() cut a `|` alternative list — the variant is a ruin")
    # ⛔ THE ALTERNATIVE-LIST MATCH MUST STOP AT THE SENTENCE'S OWN PERIOD (#15583 review,
    # P2 — measured). `.` is a SENTENCE terminator, and allowing it inside a name made the
    # match swallow the full stop (`['add | retire | merge.']`) — and made the pattern
    # quadratic on a text with no pipe at all (`'a.'*50_000` took 204 s). This probe
    # reddens if `.` returns to either name class.
    _alt = _ALTERNATIVES.search("Lead. kind: add | retire | merge. Trailing prose.")
    if _alt is None or _alt.group(0).endswith("."):
        bad.append(f"the alternative-list match swallowed the sentence's final period: "
                   f"{None if _alt is None else _alt.group(0)!r} — `.` must not be a "
                   f"name character")
    # ⛔ AND THE ENUMERATION PATTERN IS BOUNDED TOO (#15583 review, P2 — measured): the
    # same `.`-in-a-name-class shape made it quadratic (19.6 s on `'a.'*20_000`). A
    # dotted run is the pathological input; it must complete in milliseconds.
    _t0 = time.monotonic()
    _ENUMERATION.search("a." * 20_000)
    if time.monotonic() - _t0 > 0.5:
        bad.append(f"_ENUMERATION is quadratic on a dotted run "
                   f"({time.monotonic() - _t0:.1f} s) — `.` must not be a name character")
    if "full_text = exact" not in shorten("Lead. mode: hybrid = ranked; full_text = exact. Trailing prose."):
        bad.append("shorten() cut a `name = what it does` enumeration — the variant is a ruin")
    # ⛔ THE ABBREVIATION GUARD IS A LOOKBEHIND ON THE FINAL DOT (#15563 review, P2 —
    # measured). At a split point the text before the space ends `e.g.`, so `(?<!e\.g)` was
    # satisfied by that trailing `g.` and could never fire — the shipped corpus served
    # `… runs the other way, i.e. Both are returned …`, the clause behind the abbreviation
    # cut. The clause here carries no dispatch value, so ONLY the lookbehind can save it.
    for _abbrev in ("e.g.", "i.e.", "etc."):
        _cut = shorten(f"Lead. Pass operation=x, {_abbrev} a clause that must survive.")
        if "must survive" not in _cut:
            bad.append(f"shorten() split after {_abbrev!r} — the clause behind the "
                       f"abbreviation was cut: {_cut!r}")
    # ⛔ NON-VACUITY IS MEASURED ON THE DOORS THE VARIANT TREATS, NOT ON THE WHOLE CORPUS
    # (#15595). `shorten()` is a PROVISIONAL projection — lane E1 owns the authored short
    # descriptions and `--short-file` supersedes it — so this guard is about the PLACEHOLDER
    # measuring something, not a product decision about the surface.
    #
    # The denominator is the doors the projection TREATS, not the whole corpus. #15563 moved the
    # how-to out of the descriptions into `docs/ax/state-question-routing.md` — the very operation
    # `shorten()` performs — which took corpus removals from 18.00% (3,784/21,025 at the merge
    # base 9d7017730d, where the old guard passed) to 4.65% (834/17,942, where it reds), so a
    # corpus ratio reds MONOTONICALLY as that rewrite reaches more doors. The manual-bearing door
    # COUNT was 2 either side of the merge (`ROUTING_NOTE` pre, `ROUTING_POINTER` post, both
    # begin with `⛔`); what moved was the manual's SIZE on one door.
    #
    # Three invariants, each failing differently:
    #   * a ⛔ manual exists at all — asserted, not assumed: derived from the SHORTENED text it
    #     is empty by construction (that text has no `⛔` left) and the `uncut` arm dies silently;
    #   * every door carrying one IS moved, PER DOOR — the exact regression this projection
    #     exists to catch, and it hides behind any aggregate because the other doors carry it;
    #   * the doors it moves are moved materially — the SAME 95% bound, applied to the
    #     AGGREGATE over every door the projection can cut (`moved_short < moved_long * 0.95`,
    #     just below). ⛔ NO FIGURE IS GATED HERE — the only bound is that live arithmetic, and
    #     the reach line PRINTS the live keep-ratios, so this bullet must not become a second
    #     source for them: an earlier cut claimed 95.5% per door and 2802/3636 = 77.1% aggregate
    #     while `--check` printed 53.1% on its own `self-checks OK — …` line, derived from the
    #     SAME `_variant_reach` arithmetic described here (#15583 review, P2; an earlier cut of
    #     this sentence cited a line DISTANCE between the two — ~285 when written, never the
    #     "two dozen" it claimed — and a distance is exactly what its own edits move: cite the
    #     site, never a distance). It carries ONE DATED RECORD, clearly labelled as such and
    #     never as current output — measured at `e92080bda9` when this bullet was corrected:
    #     9077/17108 = 53.1% aggregate, `tortoise_create_entity` 570/868 = 65.7% per door. The
    #     corpus share is REPORTED, never gated: it falls as the surface gets leaner, which is
    #     the direction the product chose.
    #
    # ⛔ The arms measure the projection UNSCOPED — every door `shorten()` can cut — and are
    # skipped only when it resolves NONE (an all-authored `--short-file`, where `build_catalogue`
    # never calls `shorten()`). Scoping them to the residual doors made a PARTIAL file refuse a
    # projection it had not replaced, with a false "no door carries a ⛔ manual" (#15595).
    projection_used = uses_short_projection and any(n not in (short or {}) for n in live)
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
    if not calls:
        # ⛔ AN EMPTY PLAN REACHED `max()` AND RAISED. `check()` gates every run, so a
        # truncated `cases.py` produced a ValueError traceback instead of the diagnosis — the
        # empty-band finding above is the message, and the crash replaced it. `default=0` below
        # is what keeps this arm REPORTING.
        bad.append("the round-robin plan is empty — no trial to place, so the one-call-per-"
                   "cluster guard cannot be evaluated (the empty-band finding above is why)")
    for name, total in totals.items():
        widest = max((sum(1 for _, cl, _ in call if cl == name) for call in calls), default=0)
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
    # --- the CLUSTER projection (#15521) ---------------------------------------------
    # ⛔ PURE DATA + PURE FUNCTIONS, so these run on every invocation: a projection that stopped
    # tiling the case set would silently score a merged run against the wrong doors.
    stray = sorted(set(C.OPS) - set(live))
    unplaced = sorted({c["tool"] for c in C.CONFUSABLE} - set(C.OPS))
    misgrouped = sorted({c["tool"] for name, cluster in C.CLUSTERS.items() for c in cluster
                         if C.OPS.get(c["tool"], (None, None))[0] != name})
    unasked = sorted(set(C.OPS) - {c["tool"] for c in C.EASY + C.CONFUSABLE})
    doorless = sorted(set(C.CLUSTER_MEMBERS) - set(C.CLUSTER_DOORS))
    unmembered = sorted(set(C.CLUSTER_DOORS) - set(C.CLUSTER_MEMBERS))
    if stray:
        bad.append(f"the cluster projection names doors that are not live: {stray}")
    if unplaced:
        bad.append(f"confusable cases whose door is not in the projection: {unplaced} — a "
                   f"merged run would merge only part of the cluster and score the rest exact")
    if misgrouped:
        bad.append(f"cases whose projected cluster disagrees with CLUSTERS: {misgrouped}")
    if unasked:
        bad.append(f"doors merged with no labelled case: {unasked} — a merged arm nothing asks "
                   f"for measures nothing")
    if doorless or unmembered:
        # ⛔ Report, never index: `CLUSTER_MEMBERS` and `CLUSTER_DOORS` naming different clusters
        # used to `KeyError` here — discarding the diagnosis already appended above and killing
        # the UNRELATED `descriptions` run, since `check()` is unconditional.
        bad.append(f"CLUSTER_MEMBERS and CLUSTER_DOORS name different clusters "
                   f"(doorless {doorless}, unmembered {unmembered})")
    for wording, descs in C.CLUSTER_DESC.items():
        # ⛔ A non-string description raised `argument of type 'int' is not iterable` in the
        # `op not in descs.get(...)` arm below — a traceback where `check()` must report.
        notstr = sorted(k for k, d in descs.items() if not isinstance(d, str))
        if notstr:
            bad.append(f"CLUSTER_DESC[{wording!r}] holds non-string descriptions: {notstr}")
            continue
        if set(descs) != set(C.CLUSTER_DOORS):
            bad.append(f"CLUSTER_DESC[{wording!r}] does not cover exactly the doors: {sorted(descs)}")
            continue
        for cluster, ops in C.CLUSTER_MEMBERS.items():
            missing = sorted(op for op in ops if op not in descs.get(cluster, ""))
            if missing:
                # Both wordings must NAME every op, or the door is illegible for it and the op
                # level measures the omission.
                bad.append(f"CLUSTER_DESC[{wording!r}][{cluster!r}] does not name op(s) "
                           f"{missing} — the merged door would be illegible for them")
    # ⛔ A non-string value must ALSO gate `consistent`: the arms below build the merged
    # catalogue, and `"".join(...)` over an int raises a TypeError — the traceback this arm
    # exists to replace with a finding.
    desc_ok = all(set(descs) == set(C.CLUSTER_DOORS) for descs in C.CLUSTER_DESC.values())
    desc_ok = desc_ok and all(isinstance(d, str)
                              for descs in C.CLUSTER_DESC.values() for d in descs.values())
    # ⛔ The runner builds the two wordings BY NAME (`_condition_matrix`), so a renamed or
    # deleted one is a run with no third condition — or, if the check only iterated the keys
    # that exist, a GREEN gate over a table that cannot be built.
    wordings = {"projected", "authored"}
    missing_wordings = sorted(wordings - set(C.CLUSTER_DESC))
    if missing_wordings:
        bad.append(f"CLUSTER_DESC is missing the wording(s) {missing_wordings} — "
                   f"`--variants clusters` builds them by name")
    consistent = not (stray or unplaced or misgrouped or unasked or doorless or unmembered) \
        and desc_ok and not missing_wordings
    if consistent:
        shipped_chars = sum(len(d) for _, d in build_catalogue("long", False, {}))
        merged = build_catalogue("projected", False, {}, "clusters")
        merged_chars = sum(len(d) for _, d in merged)
        names = [n for n, _ in merged]
        # ⛔ UNIQUE names, not entries: a cluster door colliding with a live door (or with
        # another cluster's door) gives 13 ENTRIES and 12 doors, advertises one name twice with
        # two descriptions, and silently drops the cluster that lost its door.
        dups = sorted(n for n, c in Counter(names).items() if c > 1)
        if dups:
            bad.append(f"the merged catalogue repeats door name(s) {dups} — a cluster door "
                       f"collides with another door, so a cluster is left without one")
        doors = len(set(names))
        if doors != len(live) - len(C.OPS) + len(C.CLUSTER_DOORS):
            bad.append(f"the merged catalogue is {doors} doors, not the "
                       f"{len(live) - len(C.OPS) + len(C.CLUSTER_DOORS)} the projection implies")
        if not merged_chars < shipped_chars * 0.8:
            # The merged arm exists because it is SMALLER; if it is not, "merging buys nothing"
            # would be reported over a merge that never happened.
            bad.append(f"the merged catalogue is {merged_chars} chars against {shipped_chars} "
                       f"shipped — not materially smaller, so the merge arm measures nothing")
    # ⛔ THE SCORER MUST REPORT BOTH OF ITS NEW MISSES: one crediting any door, or ignoring
    # `op`, would read "merging is free" while measuring nothing. The probes run only when the
    # projection TILES — a guard that raised `KeyError` on the breakage it reports is no guard.
    conf = trials(C.CONFUSABLE)
    if consistent:
        right_door = {i: {"tool": C.CLUSTER_DOORS[C.OPS[c["tool"]][0]],
                          "args": {"op": C.OPS[c["tool"]][1]}} for i, (c, _) in enumerate(conf, 1)}
        levels = score_levels(conf, right_door, "clusters", with_distractors=False)
        if not (levels["cluster"]["hits"] == levels["cluster"]["n"] == levels["op"]["hits"]
                == len(conf)):
            bad.append(f"a perfect merged answer did not score perfectly ({levels['cluster']}, "
                       f"{levels['op']}) — the merged surface would be unscoreable")
        partial = {i: {"tool": a["tool"], "args": {"op": "not_this_op"}}
                   for i, a in right_door.items()}
        if score_levels(conf, partial, "clusters", with_distractors=False)["op"]["hits"]:
            bad.append("the op level credited the wrong op — the cost of merging cannot be reported")
        if len(C.CLUSTER_DOORS) > 1:
            elsewhere = {i: {"tool": next(d for c, d in C.CLUSTER_DOORS.items()
                                          if c != C.OPS[k["tool"]][0])}
                         for i, (k, _) in enumerate(conf, 1)}
            if score_levels(conf, elsewhere, "clusters",
                            with_distractors=False)["cluster"]["hits"]:
                bad.append("the cluster level credited a sibling cluster — it cannot report a miss")
        # ⛔ The fairness rule in BOTH directions: a member on the merged surface and a merged
        # door on `shipped` are names the surface does not offer.
        # ⛔ The cluster is taken FROM THE DATA: the name is an internal label, so renaming it
        # used to `StopIteration` here and kill the unrelated `descriptions` run.
        # ⛔ And the MEMBER lookup needs a default: a cluster declared first with a door but an
        # EMPTY membership is `consistent` (the tiling arms passed), so `next()` had no candidate
        # and raised a message-less StopIteration — pre-empting the door-count diagnosis that
        # this same `check()` had already appended. `check()` gates every variant, so a
        # traceback here discards the finding instead of reporting it.
        cluster0 = next(iter(C.CLUSTER_DOORS), None)
        member = next((n for n, (cl, _) in C.OPS.items() if cl == cluster0), None)
        if cluster0 is None or member is None:
            bad.append("no cluster has BOTH a merged door and at least one member, so the "
                       "fairness arms have nothing to probe — a cluster declared without a "
                       "membership is not a projection")
        else:
            if reached({"tool": member}, "clusters") != ("off-catalogue", None):
                bad.append(f"a shipped member name ({member}) was credited on the merged surface")
            if reached({"tool": member}, "shipped") != (cluster0, C.OPS[member][1]):
                bad.append(f"a shipped member name ({member}) was NOT read as its cluster on "
                           f"shipped")
            if reached({"tool": C.CLUSTER_DOORS[cluster0]}, "shipped") != ("off-catalogue", None):
                bad.append("a merged door was credited on the SHIPPED surface")
    return bad


def _plan() -> list[tuple[str, str | None, tuple[dict, str]]]:
    """Every trial, tagged with its band and — for a confusable one — its cluster.

    ⛔ INTERLEAVED on purpose. `--batch` defaults to 24 and the easy band is 26
    wordings (`evals/mcp-selection/cases.py`; it was 24 before the `tortoise_rank_options`
    case — see this note's residual below), so a naive `easy + confusable` would make
    batch 1 all-easy and every later batch all-confusable: every per-call effect
    (first-call care, a call short of trials) would land 1:1 on the band comparison the
    table reports as two separate columns.

    ⛔ RESIDUAL, measured rather than claimed away: round-robin cannot mix the LAST batch,
    because 26 easy against 38 confusable trials exhausts the easy band first. At the
    default `--batch` the three calls measure 12 easy + 12 confusable, 12 easy + 12
    confusable, and 2 easy + 14 confusable. A call that fails there therefore costs the
    confusable band AND two easy wordings — ⛔ NOT the confusable band alone, which is
    what this note said while the easy band was exactly `--batch`: adding the 26th easy
    wording pushed two of them into the last call. The long↔short comparison (the
    headline) is unaffected, since both arms are batched identically, and a short call is
    reported by `answered`/`expected` and never read as accuracy — which is the guard that
    matters.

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


def _condition_matrix(variants: str) -> list[tuple[str, str, str]]:
    """`(row label, surface, description variant)` — the distractor arm is added in `run()`.

    ⛔ The third condition is not a courtesy: a merge that only works once someone writes a
    manual for the merged door has not been shown to work under shipping conditions.
    """
    if variants == "clusters":
        return [("shipped", "shipped", "long"),
                ("clusters", "clusters", "projected"),
                ("clusters-authored", "clusters", "authored")]
    return [("long", "shipped", "long"), ("short", "shipped", "short")]


def run(transport: str, model: str, short: dict[str, str], batch: int,
        variants: str = "descriptions") -> dict:
    graded = transport == "pi"
    plan = _plan()
    queries = [q for _, _, (_, q) in plan]
    all_items = [t for _, _, t in plan]
    report: dict = {"transport": transport, "graded": graded, "variants": variants,
                    "model": model if graded else None, "batch": batch,
                    "bands": {"easy": len(C.EASY), "confusable": len(C.CONFUSABLE),
                              "easy_wordings": sum(len(c["queries"]) for c in C.EASY),
                              "confusable_wordings": sum(len(c["queries"]) for c in C.CONFUSABLE)},
                    "distractors": len(C.DISTRACTORS), "conditions": {}}
    for label, surface, desc in _condition_matrix(variants):
        for with_d in (False, True):
            cat = build_catalogue(desc, with_d, short, surface)
            ours = tokens("".join(d for n, d in cat if n.startswith("tortoise_")))
            other = tokens("".join(d for n, d in cat if not n.startswith("tortoise_")))
            if not graded:
                answers, malformed, abstained = (
                    {i: {"tool": _rank(q, cat)} for i, q in enumerate(queries, 1)}, 0, 0)
            else:
                answers, malformed, abstained = ask_model(queries, cat, model, batch,
                                                         merged=surface == "clusters")
            report["conditions"][f"{label}{'+distractors' if with_d else ''}"] = {
                "graded": graded, "surface": surface,
                "answered": len(answers), "expected": len(queries), "malformed": malformed,
                "abstained": abstained,
                "tools_offered": len(cat),
                "ours_doors": sum(1 for n, _ in cat if n.startswith("tortoise_")),
                # `args ok` is a SHIPPED-surface reading; on a merged surface the discriminator
                # is `op` (the op level), and the shipped column there would read as a failure.
                "args_measured": surface == "shipped",
                "tokens": {"ours": ours, "others": other,
                           "our_share": round(ours / max(ours + other, 1), 3)},
                "levels": score_levels(all_items, answers, surface, with_distractors=with_d),
                "easy": score([t for b, _, t in plan if b == "easy"],
                              _answers_for(plan, answers, lambda e: e[0] == "easy"), surface),
                "confusable": score([t for b, _, t in plan if b == "confusable"],
                                    _answers_for(plan, answers, lambda e: e[0] == "confusable"),
                                    surface),
                "clusters": {
                    name: score([t for _, c, t in plan if c == name],
                                _answers_for(plan, answers, lambda e, _n=name: e[1] == _n), surface)
                    for name in C.CLUSTERS},
            }
            # ⛔ THE JSON MUST NOT SHIP A STRUCTURAL ZERO AS A MEASUREMENT. The text table prints
            # `—` for a merged surface on a non-graded transport because the ranker emits no
            # `args`, so every clustered trial is a STRUCTURAL miss and the easy band is capped
            # at 20/26 (6 of its 26 wordings are clustered); `graded: false` alone does not say
            # that, since the shipped scripted rows carry the same flag and ARE ranker readings
            # this README quotes. So the unmeasurable cells become `null` and NAME why.
            if not graded and surface == "clusters":
                b = report["conditions"][f"{label}{'+distractors' if with_d else ''}"]
                b["bands_measured"] = False
                b["bands_why"] = ("the scripted transport emits no `op`, so every clustered "
                                  "trial is a structural miss: these bands measure the ranker, "
                                  "not the merged surface")
                for band in ("easy", "confusable"):
                    b[band]["hits"] = None
                    b[band]["arg_hits"] = None
                for band in b["clusters"].values():
                    band["hits"] = None
                    band["arg_hits"] = None
                    # ⛔ THE MISS LISTS GO WITH THEM. `render()` drops these rows from its defect
                    # list precisely because they are structural, so leaving them in the JSON
                    # shipped the artifact the text suppresses: `confusable.misses` held all 38
                    # clustered trials on a row the same object declares unmeasured.
                    band["misses"] = []
                for band in ("easy", "confusable"):
                    b[band]["misses"] = []
                # ⛔ AND THE `op` LEVEL — the one column the README calls "the cost of merging,
                # made visible" — is the SAME structural zero: the ranker emits no `args`, so
                # `_op()` is always None and it can never be credited. The text table already
                # prints `—` there; leaving `{hits: 0, n: 5}` in the JSON let a consumer read
                # "0% op accuracy" from the run that refuses to measure it.
                b["levels"]["op"] = {"hits": None, "n": b["levels"]["op"]["n"],
                                     "measured": False}
                b["levels"]["misses"] = [m for m in b["levels"]["misses"]
                                         if not m.get("cluster_ok")]
            else:
                report["conditions"][f"{label}{'+distractors' if with_d else ''}"][
                    "bands_measured"] = True
    return report


def _ours(report: dict, surface: str) -> int:
    """Our door count for a surface, from the run's own catalogue — so a membership edit cannot
    leave the header claiming a size the run no longer uses."""
    return next(b for b in report["conditions"].values() if b["surface"] == surface)["ours_doors"]


def _all_abstained(report: dict) -> dict[str, int]:
    """Conditions where EVERY trial abstained — a 0%-by-construction table, not a measurement.

    ⛔ Abstentions are ANSWERS and they stay in `answered` (that is the `60/62` fix). But a run
    in which the model named no door anywhere is not a reading of the surface: it describes the
    transport, and every band cell is 0 by construction. #15631's review measured the shape —
    a transport replying blank to every item produced `abstentions: {…: 62}` and `exit 0` — so
    the bucket stays (blank is `abstained`, not `malformed`, exactly as this file argues) and
    the RUN is refused instead. One predicate, used by both `render()` and `main()`, so the
    printed refusal and the exit code cannot disagree.
    """
    return {k: b["abstained"] for k, b in report["conditions"].items()
            if b["abstained"] and b["abstained"] >= b["expected"]}


def render(report: dict) -> str:
    merge = report.get("variants") == "clusters"
    label_w = max(map(len, report["conditions"])) + _LABEL_GUTTER
    out = [f"transport: {report['transport']}"
           + (f" ({report['model']})" if report["model"] else
              " — deterministic proxy; under-reports in aggregate and is NOT a selection accuracy"),
           f"items: {report['bands']['easy']} easy + {report['bands']['confusable']} confusable"
           f" ({report['bands']['easy_wordings']} + {report['bands']['confusable_wordings']} wordings)"
           f" · distractors: {report['distractors']} (fixed)"
           + (f" · surfaces: shipped-{_ours(report, 'shipped')} vs merged-{_ours(report, 'clusters')} (#15521)"
              if merge else ""), "",
           f"{'condition':{label_w}s} {'easy':>9s} {'confusable':>11s} {'args ok':>9s}"
           f" {'our tok':>8s} {'share':>6s}"]
    for key, b in report["conditions"].items():
        e, c = b["easy"], b["confusable"]
        # ⛔ The scripted transport measures no arguments at all, so a `0/62` there reads as
        # total argument failure instead of "not measured by this ranker". ⛔ And a MERGED row on
        # that transport cannot be scored at band level AT ALL: the discriminator is `op`, which
        # the ranker never emits, so every clustered trial is a STRUCTURAL miss — a `0/38` that
        # reads as "merging destroys selection" where the merge was never measured.
        blind = not report["graded"] and b["surface"] == "clusters"
        args = (f"{'—':^9s}" if not report["graded"] or not b.get("args_measured", True)
                else f"{e['arg_hits'] + c['arg_hits']:>4d}/{e['n'] + c['n']:<4d}")
        bands = (f"{'—':>9s} {'—':>11s}" if blind
                 else f"{e['hits']:>3d}/{e['n']:<5d} {c['hits']:>6d}/{c['n']:<4d}")
        out.append(f"{key:{label_w}s} {bands}"
                   f" {args} {b['tokens']['ours']:>8d} {b['tokens']['our_share']:>5.0%}")
    if merge and not report["graded"]:
        out += ["⛔ merged rows show `—` for the bands and per cluster on this transport: the ranker",
                "   emits no `op`, so its clustered trials are structural misses, not misses.",
                "   The `cluster` and `exact` levels below ARE measurable."]
    out += ["", *(["A `shipped` row minus its `+distractors` twin is the tool-load tax."] if merge
                   else ["A `long` row minus its `+distractors` twin is the tool-load tax.",
                         "A `long` row minus its `short` twin is what the description tokens bought."]),
            "", ("confusable, per cluster (wordings — the band is one number; a cluster "
                 "collapse is not):" if not merge else
                 "confusable, per cluster (wordings — the band is one number):"),
            f"{'condition':{label_w}s} " + " ".join(f"{n:>9s}" for n in C.CLUSTERS)]
    for key, b in report["conditions"].items():
        blind = not report["graded"] and b["surface"] == "clusters"
        out.append(f"{key:{label_w}s} " + " ".join(
            f"{'—':>9s}" if blind else f"{b['clusters'][n]['hits']:>4d}/{b['clusters'][n]['n']:<4d}"
            for n in C.CLUSTERS))
    if merge:
        # ⛔ THREE LEVELS, SEPARATE COLUMNS, no total — cluster can rise while op falls, and
        # averaging is how the experiment's only question hides inside one number.
        sample = next(iter(report["conditions"].values()))["levels"]
        out += ["", "the merge experiment (#15521) — did it reach the CLUSTER, then the right `op`?",
                "⛔ never averaged: cluster can rise while op falls, and that trade IS the result.",
                f"{'condition':{label_w}s} {'doors':>6s} {'cluster':>10s} {'op (of cluster)':>17s}"
                f" {'exact (unchanged ' + str(sample['exact']['n']) + ')':>20s}"]
        for key, b in report["conditions"].items():
            lv = b["levels"]
            # ⛔ `—`, not `0/n`: the ranker emits no arguments, so its op rate is unmeasurable.
            # ⛔ `—` only where the cell is structural. On a merged surface `op` comes from
            # `args`, which the scripted ranker never emits; on `shipped` it comes from the member
            # NAME (`C.OPS[tool]`), so suppressing it there hid a value the JSON of the same run
            # carried, next to the equally name-derived `cluster` and `exact` cells.
            name_derived = b["surface"] != "clusters"
            op = (f"{lv['op']['hits']}/{lv['op']['n']}"
                  if lv["op"]["n"] and (report["graded"] or name_derived) else "—")
            out.append(f"{key:{label_w}s} {b['tools_offered']:>6d} "
                       f"{lv['cluster']['hits']:>4d}/{lv['cluster']['n']:<5d} {op:>17s}"
                       f" {lv['exact']['hits']:>9d}/{lv['exact']['n']:<10d}"
                       + (f" off-catalogue {lv['off_catalogue']}" if lv["off_catalogue"] else "")
                       + (f" foreign {lv['foreign']}" if lv["foreign"] else ""))
        out += ["  `doors` counts the 30 foreign distractors too; `op`'s denominator is the "
                "cluster hits — conditional, and stated that way rather than flattered."]
    abst = {k: b["abstained"] for k, b in report["conditions"].items() if b.get("abstained")}
    if abst:
        # ⛔ An abstention is a RESULT, not a gap: the model was shown the door and declined to
        # name one. It scores a miss (a null door) and is reported here so a reader can tell
        # "chose a sibling" from "chose nothing" — two different defects.
        out += ["", f"abstentions (`tool` null or blank — no door named, scored a miss): {abst}"]
    short_ = [k for k, b in report["conditions"].items()
              if b["answered"] < b["expected"] or b["malformed"]]
    all_abs = _all_abstained(report)
    if short_ or all_abs:
        # ⛔ NO SCORED TABLE, on either shape. Round 3 measured the misaligned case still
        # printing one (`long 0/24 … 2/38`, `args ok 0/62`) with only an exit code and a line
        # at the foot distinguishing it from a measurement — and a caller that captures
        # stdout quotes the table, not the exit code. A cell short of trials under-reports
        # because the model did not answer, NOT because the surface missed.
        gaps = {k: (b["answered"], b["expected"]) for k, b in report["conditions"].items()}
        bad = {k: b["malformed"] for k, b in report["conditions"].items() if b["malformed"]}
        footer = ("A run whose every trial abstained named no door anywhere, so its bands are 0 "
                  "by construction — the transport is not measuring the surface. Re-run it."
                  if all_abs else
                  "A cell short of trials under-reports because the model did not answer, NOT "
                  "because the surface missed. Re-run before quoting anything.")
        return "\n".join([
            "\u26d4 INCOMPLETE — "
            + (", ".join(short_) + " answered fewer trials than asked" if short_
               else ", ".join(all_abs) + " abstained on every trial")
            + ", so no scored table is printed:",
            f"   answered/expected: {gaps}",
            (f"   malformed answers: {bad}" if bad else "   malformed answers: none"),
            *([f"   every trial abstained: {all_abs} — the model named no door anywhere, so "
               "every band cell would be 0 by construction"] if all_abs else []),
            footer])
    # ⛔ BAND misses only. Level misses live in a DIFFERENT label space (cluster/op), so one
    # merged list double-counted every confusable failure and buried the exact-arm ones; they
    # are printed under their own heading below instead.
    seen, misses = set(), []
    for b in report["conditions"].values():
        if not report["graded"] and b["surface"] == "clusters":
            # ⛔ Its band cells print `—` for the same reason (the ranker emits no `op`), so its
            # band misses are STRUCTURAL, not measured: listing them inflated this list 50 → 134
            # and put trials the table refuses to score into the defect list.
            continue
        for group in (b["easy"]["misses"], b["confusable"]["misses"]):
            for m in group:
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
    if merge:
        seen_lv, lv = set(), []
        for b in report["conditions"].values():
            if not report["graded"] and b["surface"] == "clusters":
                # ⛔ ONLY THE OP-DERIVED ENTRIES. These rows print `—` for `op` (no `args` on this
                # transport) but a REAL integer for `cluster`, so an answer that reached the right
                # cluster is an op-only miss and does not belong in a cluster/op defect list —
                # while a genuinely wrong cluster does. Skipping the whole row threw the measured
                # cluster misses away with it (44-hit entries absent from a list headed "across
                # conditions" that covered 2 of 6).
                for m in b["levels"]["misses"]:
                    if m.get("cluster_ok"):
                        continue
                    key_ = (m["want"], m["got"], m["query"])
                    if key_ not in seen_lv:
                        seen_lv.add(key_)
                        lv.append(m)
                continue
            for m in b["levels"]["misses"]:
                key_ = (m["want"], m["got"], m["query"])
                if key_ not in seen_lv:
                    seen_lv.add(key_)
                    lv.append(m)
        if lv:
            # Same shape as the band list above: a stated total with a prefix must SAY it is short,
            # and the columns are wide enough for `source/index_sources_from_directory`.
            shown_lv = lv[:16]
            more_lv = "" if len(shown_lv) == len(lv) else f", showing the first {len(shown_lv)}"
            out += ["", f"cluster/op misses ({len(lv)} distinct, deduped across "
                        f"conditions{more_lv}):"]
            out += [f"  want {m['want']:40s} got {m['got']!s:38s} <- {m['query'][:40]}"
                    for m in shown_lv]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--transport", choices=("scripted", "pi"), default="scripted")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="queries per model call")
    ap.add_argument("--short-file", help="{tool: description} replacing the projection rule")
    ap.add_argument("--variants", choices=("descriptions", "clusters"), default="descriptions",
                    help="descriptions = the long/short wording variant; clusters = the merged-door projection (#15521)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--check", action="store_true", help="run the self-checks only, then exit")
    args = ap.parse_args()
    # ⛔ THE AUTHORED ARM IS LOADED BEFORE THE SELF-CHECKS, not after. `check()` needs to know
    # whether the projection resolves ANY door (an all-authored file means it resolves none, and
    # its arms are skipped) — and an unreadable file is a refusal either way, so validating it
    # here fails closed instead of letting `--check` report OK for a file it never opened.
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
    # ⛔ THE VALUES TOO. Checking only the KEYS let `{"tortoise_choices": 5}` pass `--check` and
    # then die in `"".join(...)` with a TypeError — a traceback where this tool promises exit 2.
    wrong_typed = sorted(k for k, v in short.items() if not isinstance(v, str))
    if wrong_typed:
        print(f"--short-file descriptions must be strings: {wrong_typed}", file=sys.stderr)
        return 2
    if short and args.variants == "clusters":
        # ⛔ `--short-file` replaces the SHORT DESCRIPTION variant, and `--variants clusters` runs
        # no `short` arm (its third condition is the merged door's authored text). Accepting it
        # silently ran the long shipped text while `--check` reported "N door(s) authored".
        print("--short-file replaces the `short` description variant, which --variants clusters "
              "does not run — use --variants descriptions, or drop the file", file=sys.stderr)
        return 2
    uses_short = args.variants == "descriptions"
    bad = check(args.batch, short, uses_short_projection=uses_short)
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
        # ⛔ TWO SCOPE-DEPENDENT FACTS PLUS THE CORPUS SHARE, and no two of them are the same
        # quantity. `moved_*` is over the doors THIS RUN leaves to the projection; the 95% bound
        # is evaluated over EVERY door `shorten()` can cut (the arms are unscoped), so with a
        # `--short-file` those are different numbers — calling the first "the ratio the 95% bound
        # compares" named a figure the gate never used, measured 74.6% vs 77.1%. Third time this
        # class appeared here, so both are now printed and each is named. When they coincide the
        # second clause is omitted. And when the projection resolves no door there is no ratio at
        # all: `0.0% — the ratio the 95% bound compares` was a plausible-looking wrong number in
        # the eval's own stated end state (#15595).
        if not uses_short:
            # ⛔ `this run`: the reach below is a fact about the SHORT-DESCRIPTION variant.
            # `--variants clusters` scores long / merged / authored and leaves no door to
            # `shorten()`, so reporting that reach there named an object the run does not use.
            reach = ("the short-description projection is NOT measured by this variant "
                     "(`--variants clusters` scores long / merged / authored), so its reach "
                     "is not reported here")
        elif not projected:
            reach = (f"the built-in projection resolves NO door — all {len(corpus_pairs)} are "
                     f"authored by `--short-file`, so its arms are skipped and there is no "
                     f"reach to report")
        else:
            _bm, _bmn, bound_long, bound_short = _variant_reach()
            scoped = round(moved_short / moved_long * 100, 1) if moved_long else None
            bound = round(bound_short / bound_long * 100, 1) if bound_long else None
            share = (f"{scoped}% of the doors this run leaves to the projection"
                     if scoped is not None else "no door it resolves is moved")
            # Only when the two genuinely differ — otherwise the clause is noise on every run.
            gated_clause = (f"; the 95% bound compares {bound}% over every door it can cut"
                            if bound is not None and bound != scoped else "")
            corpus_share = round((corpus - moved_long + moved_short) / max(corpus, 1) * 100, 1)
            reach = (
                f"the built-in projection resolves {projected}/{len(corpus_pairs)} doors and "
                f"moves {len(moved)} of them, leaving {moved_short} of those {moved_long} chars "
                f"({share}{gated_clause}); {corpus_share}% of the {corpus}-char corpus is left, "
                f"{len(manuals)} door(s) it resolves carrying a ⛔ manual"
                + (f"; {len(short)} door(s) authored by `--short-file`" if short else ""))
        print(f"self-checks OK — {len(C.EASY)} easy + {len(C.CONFUSABLE)} confusable items, "
              f"{len(C.DISTRACTORS)} fixed distractors, scorer can report a miss; {reach}")
        # The merge arm's reach, so a reader sees the doors and tokens it moves.
        shipped = sum(len(d) for _, d in build_catalogue("long", False, {}))
        merged = sum(len(d) for _, d in build_catalogue("projected", False, {}, "clusters"))
        authored = sum(len(d) for _, d in build_catalogue("authored", False, {}, "clusters"))
        print(f"merge projection: {len(C.OPS)} doors -> {len(C.CLUSTER_DOORS)} "
              f"({len(live_descriptions()) - len(C.OPS) + len(C.CLUSTER_DOORS)} total); "
              f"{merged}/{shipped} chars projected ({merged / shipped:.0%}), "
              f"{authored} authored ({authored / shipped:.0%})")
        return 0
    try:
        report = run(args.transport, args.model, short, args.batch, args.variants)
    except TransportFailed as exc:
        print(f"\u26d4 TRANSPORT FAILED — {exc}\n"
              f"No table was produced. This is not a 0% score: nothing was measured.", file=sys.stderr)
        return 1
    gaps = {k: {"answered": b["answered"], "expected": b["expected"], "malformed": b["malformed"]}
            for k, b in report["conditions"].items()
            if b["answered"] < b["expected"] or b["malformed"]}
    # ⛔ An all-abstention condition is refused too: it parsed, it counted, and it still says
    # nothing about the surface (#15631 P1, the reviewer's documented second option).
    all_abs = _all_abstained(report)
    for k in all_abs:
        b = report["conditions"][k]
        gaps[k] = {**gaps.get(k, {"answered": b["answered"], "expected": b["expected"],
                                  "malformed": b["malformed"]}),
                   "every_trial_abstained": b["abstained"]}
    # Self-describing JSON: `--json > r.json` writes the report BEFORE the exit code is decided,
    # so the file must say for itself whether it is a measurement.
    report["complete"] = not gaps
    report["gaps"] = gaps
    print(json.dumps(report, indent=2) if args.json else render(report))
    if gaps:
        why = (" Every trial abstained in " + ", ".join(all_abs) + " — the model named no door"
               " anywhere, so every band cell would be 0 by construction.") if all_abs else ""
        print(f"\u26d4 INCOMPLETE — unanswered or unusable trials in {gaps}. This is NOT a score: "
              f"exit is non-zero so no caller can record it as a measurement.{why}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
