#!/usr/bin/env python3
"""Hybrid S1a scan-chunking harness arm (#14927).

Runs the incumbent S1 chunker and/or the opt-in Hybrid S1a scan-chunking arm
over the same source, reporting piece plans, LLM calls and (optionally) S1
narrative survival against the #14936 ladder.

Arms
----
  incumbent     `extractor_v2.chunk_transcript(edus, target=chunk_size)`
  hybrid_s1a    `tortoise.scan_chunking.plan_scan_chunks` -> single-call S1
                under the configurable token ceiling; above it, a mechanical
                boilerplate-deduped outline asks the model only for start turn
                ids and Python tiles unmodified verbatim turns.

The arm is opt-in and does not touch the default extractor path. It never
adopts Hindsight's fused-fact prompt: S1 still emits the ordinary narrative
and S2.1 keeps atomic Points/IMPL/NAND downstream.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/scan_chunking_arm.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/scan_chunking_arm.py --help`"
    )

import argparse
import json
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tortoise import scan_chunking as sc  # noqa: E402

SPLIT_SYSTEM = (
    "You split a work-session outline into consecutive task-boundary pieces. "
    "Reply with ONLY a JSON object {\"starts\": [turn ids in order]}."
)
ARMS = ("incumbent", "hybrid_s1a")


def model_split_ask(model: Any, *, max_tokens: int = 2000) -> Any:
    """Build a split `ask` that calls the production completion helper."""
    def ask(prompt: str) -> sc.Split:
        from tortoise import extractor_v2 as v2

        response = v2._complete(model, SPLIT_SYSTEM, prompt,
                                max_tokens=max_tokens, stats={})
        return sc.parse_split_reply(response)
    return ask


def plan_arm(
        edus: list[dict],
        arm: str,
        *,
        ask: Any = None,
        config: sc.ScanChunkConfig | None = None,
        chunk_size: int = 50) -> dict:
    """Plan one arm's S1 pieces without running S1."""
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}; expected one of {ARMS}")
    if arm == "incumbent":
        from tortoise import extractor_v2 as v2

        pieces = v2.chunk_transcript(edus, target=chunk_size)
        return {
            "arm": arm,
            "pieces": pieces,
            "single_call": len(pieces) == 1,
            "outline_calls": 0,
            "outline_windows": 0,
            "turns": len(edus),
            "starts": [],
            "piece_turn_counts": [len(piece) for piece in pieces],
            "piece_token_estimates": [
                sc.estimate_tokens(sc.render_edus(piece)) for piece in pieces],
            "over_cap_single_turns": [],
            "transcript_tokens": sc.estimate_tokens(sc.render_edus(edus)),
            "outline_suppressed_lines": 0,
        }

    plan = sc.plan_scan_chunks(edus, ask=ask, config=config)
    return {
        "arm": arm,
        "pieces": plan.pieces,
        "single_call": plan.single_call,
        "outline_calls": plan.outline_calls,
        "outline_windows": plan.outline_windows,
        "turns": plan.turns,
        "starts": list(plan.starts),
        "piece_turn_counts": [len(piece) for piece in plan.pieces],
        "piece_token_estimates": list(plan.piece_token_estimates),
        "over_cap_single_turns": list(plan.over_cap_single_turns),
        "transcript_tokens": plan.transcript_tokens,
        "outline_suppressed_lines": plan.outline_suppressed_lines,
    }


def run_arm(
        model: Any,
        edus: list[dict],
        arm: str,
        *,
        config: sc.ScanChunkConfig | None = None,
        chunk_size: int = 50,
        session_date: str | None = None,
        master: dict | None = None) -> dict:
    """Run one arm end to end: plan pieces, S1 each, compile the story."""
    from tortoise import extractor_v2 as v2

    split_calls = 0
    ask_fn = model_split_ask(model)

    def ask(prompt: str) -> sc.Split:
        nonlocal split_calls
        split_calls += 1
        return ask_fn(prompt)

    planned = plan_arm(
        edus, arm, ask=ask, config=config, chunk_size=chunk_size)
    stories: list[str] = []
    errors: list[str] = []
    s1_calls = 0
    for i, piece in enumerate(planned["pieces"]):
        stats: dict = {}
        s1_calls += 1
        try:
            stories.append(v2.run_s1(
                model, sc.render_edus(piece),
                session_date=session_date, stats=stats, master=master))
        except Exception as exc:  # per-chunk failure is non-fatal, as in production
            errors.append(f"S1 piece {i} failed: {type(exc).__name__}: {exc}")
    narrative = v2.compile_stories(stories)
    return {
        **{k: v for k, v in planned.items() if k != "pieces"},
        "narrative": narrative,
        "narrative_chars": len(narrative),
        "s1_calls": s1_calls,
        "split_calls": split_calls,
        "total_llm_calls": s1_calls + split_calls,
        "errors": errors,
    }


def _load_edus(args: argparse.Namespace) -> list[dict]:
    from tortoise import extractor_v2 as v2

    if args.conversation:
        payload = json.loads(Path(args.conversation).read_text())
        if isinstance(payload, dict):
            payload = payload.get("conversation") or payload.get("messages") or []
        conversation = payload
    else:
        text = Path(args.source).read_text()
        conversation = [{"role": "user", "content": text}]
    return v2._edus_from_conversation(conversation)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source", type=Path,
                        help="plain-text source (one user turn)")
    source.add_argument("--conversation", type=Path,
                        help="JSON list of {role, content} turns")
    parser.add_argument("--arms", default="both",
                        help="incumbent, hybrid_s1a, or both (default)")
    parser.add_argument("--chunk-size", type=int, default=50,
                        help="incumbent EDU chunk target (default 50)")
    parser.add_argument("--ceiling-tokens", type=int, default=None,
                        help="override single-call token ceiling")
    parser.add_argument("--piece-tokens", type=int, default=None,
                        help="override hybrid piece token cap")
    parser.add_argument("--pack-adjacent", action="store_true",
                        help="greedily pack adjacent hybrid pieces up to piece token cap")
    parser.add_argument("--session-date", default=None)
    parser.add_argument("--ladder", type=Path, default=None,
                        help="optional #14936 ladder for S1 survival scoring")
    parser.add_argument("--only-doc", default=None,
                        help="filter ladder rows to this document id (S1/S2/S3)")
    parser.add_argument("--threshold", type=float, default=None,
                        help="ladder overlap threshold (default s1_survival's)")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    arms = list(ARMS) if args.arms.strip().lower() == "both" else [
        a.strip() for a in args.arms.split(",") if a.strip()]
    for arm in arms:
        if arm not in ARMS:
            parser.error(f"unknown arm {arm!r}; expected one of {ARMS}")

    base = sc.ScanChunkConfig.from_env()
    config = sc.ScanChunkConfig(
        single_call_token_ceiling=(
            args.ceiling_tokens if args.ceiling_tokens is not None
            else base.single_call_token_ceiling),
        piece_token_cap=(
            args.piece_tokens if args.piece_tokens is not None
            else base.piece_token_cap),
        repeated_line_turns=base.repeated_line_turns,
        min_piece_turns=base.min_piece_turns,
        outline_window_turns=base.outline_window_turns,
        outline_head_chars=base.outline_head_chars,
        pack_adjacent=args.pack_adjacent,
    )

    edus = _load_edus(args)
    if not edus:
        parser.error("input produced no EDUs — nothing to chunk")

    from tools.extractor_cost_measure import _build_model
    model = _build_model()

    rows = None
    scorer = None
    if args.ladder is not None:
        tools_dir = str(_REPO / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import s1_survival as scorer

        rows = scorer.parse_ladder(args.ladder)
        if args.only_doc:
            rows = [r for r in rows if r["doc"] == args.only_doc]
            if not rows:
                parser.error(f"no ladder rows belong to {args.only_doc}")

    results = {}
    for arm in arms:
        result = run_arm(
            model, edus, arm,
            config=config, chunk_size=args.chunk_size,
            session_date=args.session_date,
            master=None)
        if scorer is not None and rows is not None:
            threshold = (
                args.threshold if args.threshold is not None
                else scorer.DEFAULT_THRESHOLD)
            scored = scorer.score(rows, result["narrative"], threshold)
            result["survival"] = {
                "gated": scored["gated"],
                "report_only": scored["report_only"],
                "overall": scored["overall"],
            }
        results[arm] = result

    summary = {
        "source": str(args.source or args.conversation),
        "turns": len(edus),
        "transcript_tokens": sc.estimate_tokens(sc.render_edus(edus)),
        "single_call_token_ceiling": config.single_call_token_ceiling,
        "piece_token_cap": config.piece_token_cap,
        "pack_adjacent": config.pack_adjacent,
        "arms": results,
    }
    if args.json_out:
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n")
    printable = json.loads(json.dumps(summary))
    for arm_result in printable["arms"].values():
        arm_result.pop("narrative", None)
    print(json.dumps(printable, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
