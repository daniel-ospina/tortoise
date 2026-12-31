"""Serial development screen for #16175. No graph client or commit.

Input is a frozen JSONL slice, one object per case. Each has an id, conversation
(role/content turns), optional mode, session_date and search (a frozen search_graph
result), protected and forbidden maps of label to [payload section, field subset],
and bad_merges (pairs of mention name and prohibited target id). Optional
input_tokens is the frozen source count for computing amplification. For example,
"protected": {"limit": ["points", {"content": "The limit is 12."}]}.
Matching uses exact fields on one emitted record. Labels are local diagnostics,
not a semantic scorer. Use a separate approved synthetic slice and budget for
live runs. The default only prints the matrix. Never use for LongMemEval.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036
    raise SystemExit(
        f"tools/extractor_pair.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "uv run python tools/extractor_pair.py --help"
    )

import argparse
import hashlib
import json
import os
import time
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from tortoise import extractor_v2 as extractor
from tortoise import s2_decision_seam as decisions
from tortoise.model_adapters import EXTRACTION_EVAL_MODELS
from tortoise.token_rates import RATE_TABLE_VERSION, lookup_rate

ARMS = ("option_a", "option_b", "option_bc")
MODELS = ("deepseek-v4.1-flash", "qwen4-35b-a3b", "qwen3-32b")

#: Every extractor behaviour switch this screen's path reads is pinned here, at
#: its shipped production default, for the whole screen and echoed on each row:
#: an ambient flag must never be what separates one arm from another. The local
#: Stage-1 NLI backend knobs (TORTOISE_S3_DISPATCH_STAGE1_BACKEND/_MODEL/
#: _ONNX_PATH) resolve per machine and are deliberately not pinned; its
#: confidence bands are product defaults and are pinned below.
PINNED_ENV = {
    "TORTOISE_EXTRACTOR_PROMPT": "",
    "TORTOISE_EXTRACTOR_MAX_TOKENS": "",
    "TORTOISE_EXTRACTOR_ESCALATION_TOKENS": "",
    "TORTOISE_EXTRACTOR_CHUNK_TOKENS": "8000",
    "TORTOISE_EXTRACTOR_CHUNK_MIN_TURNS": "3",
    "TORTOISE_EXTRACTOR_CHUNK_MAX_TURNS": "50",
    "TORTOISE_EXTRACTOR_DOCUMENT_PIECE_TOKENS": "1500",
    "TORTOISE_PARTIAL_GAP_FILL": "1",
    "TORTOISE_STATE_VALUE_VERBATIM": "1",
    "TORTOISE_REFERENTIALITY": "0",
    "TORTOISE_VET": "0",
    "TORTOISE_VALUE_GATE": "1",
    "TORTOISE_CLASSIFY_LATER": "0",
    "TORTOISE_S2_DECISION_SEAM": "0",
    "TORTOISE_S3_DISPATCH_JEV": "0",
    "TORTOISE_S3_DISPATCH_ESCALATE": "1",
    "TORTOISE_S3_DISPATCH_STAGE1": "1",
    "TORTOISE_S3_DISPATCH_STAGE1_AUTO_PASS_MIN": "0.86",
    "TORTOISE_S3_DISPATCH_STAGE1_PROPOSE_MIN": "0.80",
    "TORTOISE_S3_DISPATCH_STAGE1_MARGIN": "0.15",
    "TORTOISE_JSON_MODE": "1",
    "TORTOISE_S4_EMBED_JSON": "",
    "TORTOISE_SESSION_LLM_MOCK": "",
    "TORTOISE_OPENROUTER_ZDR": "0",
    "TORTOISE_OPENROUTER_PROVIDER_ROUTING": "",
    "TORTOISE_RENARRATE_KEEP_RATE": "",
    "TORTOISE_DEDUP_ADJUDICATOR": "",
    "TORTOISE_LABEL_ORDER": "",
    "TORTOISE_LABEL_ORDER_SEED": "",
    "TORTOISE_EXTRACTOR_O11": "",
}


def _matches(result, probe):
    section, required = probe
    rows = (result if section == "relations" else result.get("payload") or {}).get(section)
    return any(all(k in row and row[k] == v for k, v in required.items())
               for row in rows or [] if isinstance(row, dict))


def _diagnose(case, result):
    stats = result["stats"]
    llm = stats["llm"]
    return {
        "missed_protected": [k for k, v in case["protected"].items() if not _matches(result, v)],
        "false_positives": [k for k, v in case["forbidden"].items() if _matches(result, v)],
        "bad_merges": [[r["name"], r["resolves_to"]] for r in result.get("resolution", [])
                       if [r["name"], r["resolves_to"]] in case["bad_merges"]],
        "held": len(result.get("resolution_held", [])),
        # Disclosure only: a truncation recovered by the escalation rung stays
        # recorded here and is not a reason to abort a fully measured row.
        "truncated": llm["truncated"], "retries": llm.get("retries", 0),
        "errors": result["errors"],
        "failed_chunks": stats["failed_chunks"], "failed_pieces": stats["document_pieces_failed"],
        "repair": stats.get("partial_gap_fill"), "shadow": stats.get("shadow_salience"),
        "by_stage": llm["by_stage"], "classify_enabled": result["classify_later"]["enabled"],
        "dispatch": result.get("connection_dispatch", {}).get("stats", {}).get("bands"),
    }


def _charge(provider, model, usage, served=None):
    """USD without per-call rounding. Missing measurements propagate to the total.

    ``served`` is the model id the response echoed. A versioned build of the
    requested route (``jev-latest`` → ``jev-1.14.0``, ``qwen4-35b-a3b`` →
    ``qwen4-35b-a3b-preview``) is the route answering and keeps its price; a
    different model cannot be priced from the requested route's rate row, so its
    rate-book charge stays unknown. A charge the provider itself reported is real
    spend for the call that was made and is kept either way. ``served`` rides on
    every row so the concrete model is never lost.
    """
    usage = usage if isinstance(usage, dict) else {}
    served = served if isinstance(served, str) and served.strip() else None
    substituted = served is not None and not decisions._served_is_version_of(model, served)
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    output = usage.get("completion_tokens", usage.get("output_tokens"))
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None:
        hit = details.get("cached_tokens", 0)
    reported = decisions._finite(usage.get("cost", usage.get("cost_usd")))
    row = dict(provider=provider, model=model, served=served, prompt=prompt, output=output,
               cached=hit, usd=None, source="unknown")
    rate = (None if substituted else
            lookup_rate("typesafe-eval" if provider == "typesafe" else provider, model))
    if reported is not None and reported >= 0:
        row.update(usd=str(reported), source="reported")
    elif (not substituted and rate and type(prompt) is int and type(hit) is int
          and prompt >= hit >= 0 and provider != "openrouter"):
        if output is None and rate["completion_per_1m"] == 0:
            output = 0
            row["output"] = 0
        cache = rate.get("cache_read_per_1m")
        if type(output) is int and output >= 0 and (not hit or cache is not None):
            cost = ((prompt - hit) * Decimal(str(rate["prompt_per_1m"]))
                    + hit * Decimal(str(cache or 0))
                    + output * Decimal(str(rate["completion_per_1m"]))) / 1_000_000
            row.update(usd=str(cost), source="rate_book")
    return row


def _run(case, arm, model, provider):
    """Run one isolated case. Patch scope is process-wide, so never parallelize in-process.

    The screen compares explicit single-model routes, so every arm -- including
    the incumbent control -- routes the S3 escalate rung to the same paired
    model object instead of the ambient reader model (TORTOISE_ASK_MODEL /
    TORTOISE_S3_ESCALATE_MODEL). That keeps the route matched and its spend in
    the charge rows; ``escalate_model`` on the row names it.
    """
    charges = []
    model._paired_eval = True

    def capture(**kw):
        charges.append(_charge(kw["provider"], kw["model_id"], kw["usage"],
                               served=getattr(model, "last_served_model", None)))

    model.usage_sink = capture
    send = decisions._http_post

    def observe(payload, *, timeout, provider):
        row = _charge(provider.name, provider.model, {})
        charges.append(row)
        questions = payload["questions"]
        first = next(iter(questions))
        options = questions[first].get("criteria") or {}
        row["stage"] = ("salience" if "mechanical" in options else
                        "identity" if "candidate_0" in options else
                        "vet" if first.startswith("keep_") else
                        "nli" if first.startswith("rel_") else "choice")
        raw = send(payload, timeout=timeout, provider=provider)
        if not isinstance(raw, dict):
            return raw
        row.update(_charge(provider.name, provider.model, raw.get("usage"),
                           served=raw.get("model")))
        try:
            answers, _, _ = decisions._parse_response(provider, raw, questions)
            for name, question in questions.items():
                if question["type"] == "choice":
                    decisions._choice(answers, name, list(question["criteria"]))
                elif question["type"] == "score":
                    decisions._score(answers, name, question["criteria"])
                elif question["type"] == "noul":
                    decisions._noul(answers, name)
        except (decisions.SchemaViolation, decisions.Unavailable):
            row["schema_reject"] = True
        return raw

    # A and B use the chat model. Only B+C requests a decision provider.
    env = dict(PINNED_ENV, TORTOISE_EXTRACTOR_EXPERIMENT=arm, TORTOISE_DECISION_PROVIDER=provider)
    spec = decisions.resolve_provider(provider)
    env.update({decisions.MODEL_ENV: spec.model, decisions.BASE_URL_ENV: spec.base_url})
    started = time.monotonic()
    with patch.dict(os.environ, env), patch.object(decisions, "_http_post", observe), patch.object(
            extractor, "search_graph", return_value=deepcopy(case.get("search", {
                "mode": "fixture", "entities": [], "events": [], "points": [], "degraded": False}))):
        result = extractor.extract_session_v2(
            model, deepcopy(case["conversation"]), session_id=case["id"],
            extract_mode=case.get("mode", "session"), session_date=case.get("session_date"))
    trace = _diagnose(case, result)
    chat_calls = sum("stage" not in x for x in charges)
    # Completeness is a property of the CHARGE ROWS: every billed call priced and
    # present. A recovered truncation or a transient retry is disclosed on the
    # row (`truncated`, `retries`) and does not make a measured row unusable.
    complete = (chat_calls > 0 and all(x["usd"] is not None for x in charges)
                and not result["errors"])
    trace["schema_rejects"] = sum(bool(x.get("schema_reject")) for x in charges)
    trace["cost_source"] = sorted({x["source"] for x in charges})
    counts = [n for x in charges for n in (x["prompt"], x["output"])]
    trace["total_tokens"] = (sum(counts) if counts and all(type(n) is int and n >= 0
                                                          for n in counts) else None)
    source_tokens = case.get("input_tokens")
    trace["input_tokens"] = source_tokens
    trace["amplification"] = (trace["total_tokens"] / source_tokens
                              if type(source_tokens) is int and source_tokens > 0
                              and trace["total_tokens"] is not None else None)
    total = str(sum(Decimal(x["usd"]) for x in charges)) if complete else None
    substitutions = sorted({(x["model"], x["served"]) for x in charges
                            if x["served"] is not None
                            and not decisions._served_is_version_of(x["model"], x["served"])})
    return dict(trace, calls=charges, cost_usd=total, rate_book=RATE_TABLE_VERSION,
                env=dict(env), served_mismatches=substitutions,
                escalate_model=dict(route="paired_eval_model",
                                    provider=getattr(model, "provider", None),
                                    model=getattr(model, "id", None)),
                elapsed_s=time.monotonic() - started)


def _incomplete(row):
    """A row whose measurement cannot be trusted; a live run stops on any of these."""
    return bool(row["errors"] or row["cost_usd"] is None or row["schema_rejects"]
                or row["total_tokens"] is None or row["served_mismatches"]
                or (row["input_tokens"] is not None and row["amplification"] is None))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slice", type=Path)
    parser.add_argument("--models", nargs="+", choices=EXTRACTION_EVAL_MODELS, default=MODELS)
    parser.add_argument("--decider", choices=("typesafe", "perplexity"), default="perplexity")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--execute", action="store_true", help="Requires separate spend approval")
    args = parser.parse_args()
    data = args.slice.read_bytes()
    cases = [json.loads(line) for line in data.splitlines() if line.strip()]
    if not cases or len({c["id"] for c in cases}) != len(cases):
        parser.error("Expected a non-empty slice with unique case IDs")
    for case in cases:
        if not case["conversation"] or case.get("mode", "session") not in ("session", "document"):
            parser.error("Invalid conversation or mode")
        for probes in (case["protected"], case["forbidden"]):
            for section, fields in probes.values():
                if not section or not isinstance(fields, dict) or not fields:
                    parser.error("Expected a section and a non-empty record subset")
        if not isinstance(case["bad_merges"], list):
            parser.error("Expected a list of prohibited merges")
    if args.execute:
        if not decisions.is_available(args.decider):
            parser.error("Missing decision provider credential")
        for name in args.models:
            with closing(EXTRACTION_EVAL_MODELS[name]()) as model:
                if not model.api_key.strip():
                    parser.error(f"Missing credential for {name}")
    for case in cases:
        for name in args.models:
            for arm in ARMS:
                row = dict(case=case["id"], model=name, arm=arm, decider=args.decider,
                           revision=args.revision, slice_sha256=hashlib.sha256(data).hexdigest(),
                           executed=args.execute)
                if args.execute:
                    with closing(EXTRACTION_EVAL_MODELS[name]()) as model:
                        row.update(_run(case, arm, model, args.decider))
                print(json.dumps(row, ensure_ascii=False), flush=True)
                if args.execute and _incomplete(row):
                    raise SystemExit("Incomplete measurement. Stop and inspect the trace.")


if __name__ == "__main__":
    main()
