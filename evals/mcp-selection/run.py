"""Score `evals/mcp-selection/cases.py` — see that file's META, and this eval's README.

Two transports, and the difference between them is the point:

* ``--transport scripted`` (default) — a deterministic BM25 ranker over the shipped
  descriptions. **No model, no cost, runs anywhere.** It answers a narrower question
  than an agent does: *does the description's own vocabulary reach its tool, more
  than it reaches a sibling or a foreign tool?* That is a LOWER BOUND — an agent
  disambiguates wording a bag of words cannot, and this ranker misses synonyms
  ("save that" is not "create"). It is reproducible and it moves when a description
  moves, which is what the variant comparison needs; it is NOT a selection accuracy
  and must not be quoted as one. It is also not a replayed transcript: a replayed
  transcript measures the recording, and this eval exists to measure the description.
* ``--transport pi`` — a real model call per batch, tool definitions in, tool names
  out. **This is the graded number.** Every call runs with no builtin tools, no
  AGENTS.md, no skills and no extensions (``-nt -nc -ns -ne``) in a scratch cwd, so
  the model sees ONLY the catalogue — the condition an agent is in when the tool
  list is loaded and nothing else.

    python3 evals/mcp-selection/run.py                     # fast, no cost
    python3 evals/mcp-selection/run.py --transport pi      # the graded run
    python3 evals/mcp-selection/run.py --json > r.json

⛔ This adds no tool, no resource and no framework. It reads `TOOL_REGISTRY` (the
same source `evals/mcp-surface/` drives); its only new artifacts are the labelled
table and this scorer.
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

from tortoise.tool_registry import TOOL_REGISTRY  # noqa: E402

import cases as C  # noqa: E402

CHARS_PER_TOKEN = 4.0


def live_descriptions() -> dict[str, str]:
    """The shipped surface, as the agent receives it: name -> description."""
    return {t.name: (t.description or "") for t in TOOL_REGISTRY}


# --- the SHORT variant ---------------------------------------------------------
# The projection rule, as the research settled it: text earns its place in context if
# omitting it would cause a WRONG TOOL CHOICE or a REFUSED CALL. That keeps the lead
# paragraph — what the tool is, the dispatch values that select its arm, the sibling
# pointer — and drops the `⛔` how-to block (routing tables, worked examples, which
# knobs are refused) plus the declared response shape.
#
# ⛔ This is NOT the final wording. Lane E1 owns the authored short descriptions;
# `--short-file` takes its output as `{tool: description}` and replaces this
# projection, so the experiment re-runs unchanged when E1 lands.
_MANUAL = re.compile(r"\n?\s*⛔")
_RETURN_SHAPE = re.compile(r"\s*Returns \{[^}]*\}")


def shorten(desc: str) -> str:
    """Project a shipped description down to its selection material.

    Deliberately blunt: it keeps whatever authoring put in the lead, so a door that
    carries no manual (most of them) is unchanged and the variant moves only for the
    doors that do. That is the honest shape of the question — "are the how-to tokens
    load-bearing for SELECTION" — not "is a 400-char cut still usable".
    """
    head = _MANUAL.split(desc.strip(), maxsplit=1)[0]
    head = _RETURN_SHAPE.sub("", head).replace(". — ", ". ").replace("..", ".")
    return head.strip()


def build_catalogue(variant: str, with_distractors: bool, short: dict[str, str]) -> list[tuple[str, str]]:
    long = live_descriptions()
    cat = ([(n, short.get(n) or shorten(d)) for n, d in long.items()] if variant == "short"
           else list(long.items()))
    return cat + (list(C.DISTRACTORS) if with_distractors else [])


def tokens(text: str) -> int:
    return round(len(text) / CHARS_PER_TOKEN)


# --- transport 1: the deterministic ranker -------------------------------------
_WORD = re.compile(r"[a-z0-9]+")


def _toks(text: str) -> list[str]:
    words = _WORD.findall(text.lower())
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]


def _rank(query: str, catalogue: list[tuple[str, str]]) -> str:
    """BM25 (`k1=1.2`, `b=0.75`) over `name name name + description`.

    The name is repeated because it is part of what a model reads, and discounted by
    nothing else — a server's own prefix (`tortoise_`) is the one token every tool
    here shares, so its idf is near zero and it separates nothing.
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


def _one_call(queries: list[str], catalogue: list[tuple[str, str]], model: str) -> list[dict]:
    cat = "\n".join(f"{n} :: {d}" for n, d in catalogue)
    prompt = _PROMPT.format(catalogue=cat,
                            requests="\n".join(f"{i}. {q}" for i, q in enumerate(queries, 1)))
    base = ["pi", "-p", "--no-session", "-nt", "-nc", "-ns", "-ne", "--model", model,
            "--system-prompt", "You are a deterministic tool-selection function. JSON only."]
    for attempt in range(2):
        ask = prompt if attempt == 0 else prompt + "\n\nYour previous reply was not valid JSON. Reply with the JSON object only."
        out = subprocess.run(base + [ask], capture_output=True, text=True, timeout=900,
                             cwd=tempfile.mkdtemp(prefix="mcp-selection-")).stdout
        body = out[out.find("{"): out.rfind("}") + 1] if "{" in out else ""
        try:
            return json.loads(body).get("answers", [])
        except (ValueError, AttributeError):
            continue
    return []


def ask_model(queries: list[str], catalogue: list[tuple[str, str]], model: str,
              batch: int = 24) -> dict[int, dict]:
    """Answer in batches, renumbered per batch and mapped back to the global index."""
    got: dict[int, dict] = {}
    for start in range(0, len(queries), batch):
        chunk = queries[start:start + batch]
        for a in _one_call(chunk, catalogue, model):
            if isinstance(a, dict) and isinstance(a.get("i"), int) and 1 <= a["i"] <= len(chunk):
                got[start + a["i"]] = a
    return got


# --- scoring -------------------------------------------------------------------
def trials(cases: list[dict]) -> list[tuple[dict, str]]:
    """One trial per WORDING; an `arguable` item is excluded, both answers stated."""
    return [(c, q) for c in cases if not c.get("arguable") for q in c["queries"]]


def score(items: list[tuple[dict, str]], answers: dict[int, dict]) -> dict:
    hits = arg_hits = 0
    misses = []
    for i, (case, query) in enumerate(items, 1):
        got = answers.get(i) or {}
        if got.get("tool") == case["tool"]:
            hits += 1
            want, got_args = case.get("args") or {}, got.get("args") or {}
            if not want or all(k in got_args for k in want):
                arg_hits += 1
        else:
            misses.append({"query": query, "want": case["tool"], "got": got.get("tool"),
                           "why": case.get("why", "")})
    return {"n": len(items), "hits": hits, "arg_hits": arg_hits, "misses": misses}


def run(transport: str, model: str, short: dict[str, str], batch: int) -> dict:
    report: dict = {"transport": transport, "model": model if transport == "pi" else None,
                    "bands": {"easy": len(C.EASY), "confusable": len(C.CONFUSABLE)},
                    "distractors": len(C.DISTRACTORS), "conditions": {}}
    for variant in ("long", "short"):
        for with_d in (False, True):
            cat = build_catalogue(variant, with_d, short)
            ours = tokens("".join(d for n, d in cat if n.startswith("tortoise_")))
            other = tokens("".join(d for n, d in cat if not n.startswith("tortoise_")))
            easy, conf = trials(C.EASY), trials(C.CONFUSABLE)
            queries = [q for _, q in easy + conf]
            if transport == "scripted":
                answers = {i: {"tool": _rank(q, cat)} for i, q in enumerate(queries, 1)}
            else:
                answers = ask_model(queries, cat, model, batch)
            report["conditions"][f"{variant}{'+distractors' if with_d else ''}"] = {
                "tools_offered": len(cat),
                "tokens": {"ours": ours, "others": other,
                           "our_share": round(ours / max(ours + other, 1), 3)},
                "easy": score(easy, answers),
                "confusable": score(conf, {i - len(easy): a for i, a in answers.items()
                                           if i > len(easy)}),
            }
    return report


def render(report: dict) -> str:
    out = [f"transport: {report['transport']}"
           + (f" ({report['model']})" if report["model"] else " — deterministic ranker, LOWER BOUND only"),
           f"wordings: {report['bands']['easy']} easy + {report['bands']['confusable']} confusable items"
           f" · distractors: {report['distractors']} (fixed)", "",
           f"{'condition':22s} {'easy':>9s} {'confusable':>11s} {'args ok':>9s} {'our tok':>8s} {'share':>6s}"]
    for key, b in report["conditions"].items():
        e, c = b["easy"], b["confusable"]
        out.append(f"{key:22s} {e['hits']:>3d}/{e['n']:<5d} {c['hits']:>6d}/{c['n']:<4d}"
                   f" {e['arg_hits'] + c['arg_hits']:>4d}/{e['n'] + c['n']:<4d}"
                   f" {b['tokens']['ours']:>8d} {b['tokens']['our_share']:>5.0%}")
    out += ["", "A `long` row minus its `+distractors` twin is the tool-load tax.",
            "A `long` row minus its `short` twin is what the description tokens bought."]
    seen, misses = set(), []
    for b in report["conditions"].values():
        for band in ("easy", "confusable"):
            for m in b[band]["misses"]:
                k = (m["want"], m["got"], m["query"])
                if k not in seen:
                    seen.add(k)
                    misses.append(m)
    if misses:
        out += ["", f"misses ({len(misses)} distinct, deduped across conditions):"]
        for m in misses[:16]:
            out.append(f"  want {m['want']:38s} got {str(m['got']):38s} <- {m['query'][:56]}")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--transport", choices=("scripted", "pi"), default="scripted")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--batch", type=int, default=24, help="queries per model call")
    ap.add_argument("--short-file", help="{tool: description} replacing the projection rule")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    short = json.loads(Path(args.short_file).read_text()) if args.short_file else {}
    report = run(args.transport, args.model, short, args.batch)
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
