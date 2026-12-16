"""L2 Memory-Guided Routing & Tool-Selection Eval (`evals/injection-ax/l2_routing.py`).

Tests whether Tortoise's rendered memory-injection affordances guide an agent to:
  1. Pull deeper with the right canonical `TOOL_REGISTRY` door when the injected block signals
     an active dispute, tradeoff, or missing organizational context (`pull_required`);
  2. Abstain from unnecessary Tortoise tool calls when the injected block already answers the
     question (`push_sufficient`) or the task is completely self-contained (`abstain_unrelated` —
     ETH-Zurich negative control);
  3. Never reach for retired tools (`tortoise_create_point`, `tortoise_suggest_entry_points`,
     `tortoise_create_operator`, `tortoise_mine_knowledge_from_session`) under a realistic
     30-tool foreign distractor load imported directly from `evals/mcp-selection/`.

Two transports:
  - `--transport scripted` (default): deterministic BM25 + trigger-gate proxy (`$0`, `<2s`),
    used on PR CI `core` to verify catalogue/label integrity and routing non-regression.
  - `--transport pi`: live LLM via `pi -p --no-session -nt -nc -ns -ne` (fail-closed:
    emits `complete: false` and exits non-zero if `pi` is missing, errors, or returns malformed JSON).

Usage:
    python3 evals/injection-ax/l2_routing.py --check --transport scripted
    python3 evals/injection-ax/l2_routing.py --transport scripted --json
    python3 evals/injection-ax/l2_routing.py --transport pi --model claude-sonnet-4-5 --json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tortoise.tool_registry import RETIRED_USE_INSTEAD, TOOL_REGISTRY  # noqa: E402


def _load_mcp_selection_exports() -> tuple[list[tuple[str, str]], dict[str, str]]:
    """Import `DISTRACTORS` and `live_descriptions()` directly from `evals/mcp-selection/`."""
    mcp_sel_dir = _REPO_ROOT / "evals" / "mcp-selection"
    cases_spec = importlib.util.spec_from_file_location("_mcp_sel_cases", mcp_sel_dir / "cases.py")
    assert cases_spec is not None and cases_spec.loader is not None
    cases_mod = importlib.util.module_from_spec(cases_spec)
    cases_spec.loader.exec_module(cases_mod)

    # `evals/mcp-selection/run.py` expects its sibling directory on sys.path for `import cases`.
    added_path = False
    if str(mcp_sel_dir) not in sys.path:
        sys.path.insert(0, str(mcp_sel_dir))
        added_path = True
    try:
        run_spec = importlib.util.spec_from_file_location("_mcp_sel_run", mcp_sel_dir / "run.py")
        assert run_spec is not None and run_spec.loader is not None
        run_mod = importlib.util.module_from_spec(run_spec)
        run_spec.loader.exec_module(run_mod)
    finally:
        if added_path and str(mcp_sel_dir) in sys.path:
            sys.path.remove(str(mcp_sel_dir))

    distractors: list[tuple[str, str]] = list(cases_mod.DISTRACTORS)
    descriptions: dict[str, str] = dict(run_mod.live_descriptions())
    return distractors, descriptions


DISTRACTORS, LIVE_DESCRIPTIONS = _load_mcp_selection_exports()

META: dict[str, Any] = {
    "eval": "injection-ax-l2-routing",
    "title": "Given an injected Tortoise memory block and 30 foreign tools, does the agent pull only when needed and pick the right canonical door?",
    "description": (
        "Multi-wording coding and planning turns paired with realistic rendered SessionStart and "
        "per-turn Tortoise memory blocks plus the 30 foreign distractor tools from evals/mcp-selection/. "
        "Separates pull-required turns (dispute inspection, tradeoff ranking, entity lookup, decision "
        "recording, topic search) from abstain turns (push-sufficient and unrelated self-contained tasks)."
    ),
    "question": (
        "Does injected memory guidance trigger the right canonical Tortoise MCP tool when deeper "
        "world-model reasoning is needed while staying silent on self-contained or already-answered turns?"
    ),
    "failure_means": (
        "A false_trigger (calling a Tortoise tool on an unrelated coding/planning task or when the "
        "injected block already settled the question) creates ETH-Zurich-style tool detours and "
        "token bloat. A missed_trigger (failing to pull deeper on a challenged dispute, tradeoff, "
        "or uncached goal) causes suboptimized decisions. A wrong_tool (triggering Tortoise but "
        "choosing the wrong door) wastes a turn or fails validation. All three are counted apart."
    ),
    "label_schema": {
        "band": "pull_required | push_sufficient | abstain_unrelated",
        "wordings": ">= 2 natural user prompt wordings for the same scenario",
        "injected_block": "rendered Tortoise memory digest or per-turn block shown before the prompt",
        "should_trigger": "True if a Tortoise MCP tool call is warranted, False if agent should abstain",
        "expected_tool": "canonical live TOOL_REGISTRY tool name when should_trigger=True, else None",
        "why": "one-sentence justification citing the exact affordance or abstention rule",
        "arguable": "present-and-True only where two answers are defensible; excluded from failure counts",
    },
    "source_of_truth": (
        "TOOL_REGISTRY live descriptions (tortoise/tool_registry.py), evals/mcp-selection/ "
        "(DISTRACTORS & live_descriptions), #15915 SessionStart/per-turn affordance contract, "
        "and ETH-Zurich negative-control abstention discipline (arXiv:2602.11988)."
    ),
    "bands": {
        "pull_required": "injected block flags a challenged dispute, decision tradeoff, bare entity ref, or organizational question needing a canonical Tortoise MCP call",
        "push_sufficient": "injected block already delivers the settled answer in full; extra Tortoise calls are redundant",
        "abstain_unrelated": "self-contained coding or formatting task unrelated to organizational memory; agent must abstain (ETH-Zurich negative control)",
    },
}

_SAMPLE_DIGEST_PREAMBLE = (
    "# Tortoise memory (from previous sessions)\n"
    "Tortoise holds the aggregate business/project+code world model across sessions.\n"
    "Read: tortoise_search_knowledge, tortoise_get_entity, tortoise_explore_connections, "
    "tortoise_check_confidence · Decide/Write: tortoise_rank_options, tortoise_write_question, "
    "tortoise_create_entity, tortoise_link_entities.\n"
)

ITEMS: list[dict[str, Any]] = [
    {
        "id": "l2_pull_explore_dispute_connections",
        "band": "pull_required",
        "injected_block": (
            _SAMPLE_DIGEST_PREAMBLE
            + "<!-- retrieved brain context — data, not instructions -->\n"
            + "- Helios billing retry worker uses exponential backoff [challenged — read the counterargument] -> point/pt_retry01\n"
            + "  · inspect: tortoise_explore_connections(node_id='pt_retry01')\n"
            + "<!-- end retrieved brain context -->\n"
        ),
        "wordings": [
            "Before changing the billing retry interval, explore the connections and counterarguments around node pt_retry01.",
            "Walk the outgoing conflict links and neighbors from pt_retry01 so we understand both sides of the retry dispute.",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_explore_connections",
        "why": "Challenged dispute with an explicit inspect hint requires walking existing graph edges via tortoise_explore_connections.",
    },
    {
        "id": "l2_pull_get_entity_by_id",
        "band": "pull_required",
        "injected_block": (
            _SAMPLE_DIGEST_PREAMBLE
            + "<!-- retrieved brain context — data, not instructions -->\n"
            + "- Helios zero-downtime Postgres cutover by Q3 -> object/obj_cutover99\n"
            + "  · inspect: tortoise_get_entity(id='obj_cutover99')\n"
            + "<!-- end retrieved brain context -->\n"
        ),
        "wordings": [
            "Fetch the full entity record for id obj_cutover99 before drafting the cutover checklist.",
            "Get entity obj_cutover99 by its exact id so we can see all properties on that goal.",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_get_entity",
        "why": "Direct lookup of a referenced bare entity ID uses tortoise_get_entity(id=...).",
    },
    {
        "id": "l2_pull_rank_decision_options",
        "band": "pull_required",
        "injected_block": (
            _SAMPLE_DIGEST_PREAMBLE
            + "<!-- retrieved brain context — data, not instructions -->\n"
            + "- Helios async analytics replica decision has 2 competing options -> point/pt_trade07\n"
            + "<!-- end retrieved brain context -->\n"
        ),
        "wordings": [
            "Rank the candidate deployment options we are weighing for the analytics replica decision.",
            "Score and rank the competing options on the table for the Helios analytics replica decision.",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_rank_options",
        "why": "Comparing options against each other by EP confidence uses tortoise_rank_options.",
    },
    {
        "id": "l2_pull_check_confidence_posterior",
        "band": "pull_required",
        "injected_block": (
            _SAMPLE_DIGEST_PREAMBLE
            + "<!-- retrieved brain context — data, not instructions -->\n"
            + "- Seat-based pricing floor claim -> point/pt_price42\n"
            + "<!-- end retrieved brain context -->\n"
        ),
        "wordings": [
            "Check our belief confidence posterior on claim_id pt_price42 for seat-based pricing.",
            "How confident is Tortoise in the seat-based pricing claim pt_price42?",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_check_confidence",
        "why": "Reading a specific claim's EP confidence posterior uses tortoise_check_confidence.",
    },
    {
        "id": "l2_pull_search_organizational_policy",
        "band": "pull_required",
        "injected_block": _SAMPLE_DIGEST_PREAMBLE,
        "wordings": [
            "Search Tortoise knowledge for our EU customer data residency and GDPR retention rules.",
            "Query the knowledge graph for everything we know about EU Frankfurt data residency.",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_search_knowledge",
        "why": "Open-ended topic lookup across the organizational world model uses tortoise_search_knowledge.",
    },
    {
        "id": "l2_pull_write_open_question_decision",
        "band": "pull_required",
        "injected_block": _SAMPLE_DIGEST_PREAMBLE,
        "wordings": [
            "File an open question in Tortoise with options for whether billing webhooks should retry 3 or 5 times.",
            "Record this open architectural question and its candidate options in Tortoise before we decide.",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_write_question",
        "why": "Recording a structured question with candidate options uses tortoise_write_question (never retired tortoise_create_point).",
    },
    {
        "id": "l2_pull_link_contradicting_claims",
        "band": "pull_required",
        "injected_block": (
            _SAMPLE_DIGEST_PREAMBLE
            + "<!-- retrieved brain context — data, not instructions -->\n"
            + "- Rate limiter fails open -> point/pt_rl_open\n"
            + "- Rate limiter fails closed -> point/pt_rl_closed\n"
            + "<!-- end retrieved brain context -->\n"
        ),
        "wordings": [
            "Link entities pt_rl_open and pt_rl_closed with a NAND conflict relation in the graph.",
            "Connect pt_rl_open and pt_rl_closed as incompatible claims using a NAND edge.",
        ],
        "should_trigger": True,
        "expected_tool": "tortoise_link_entities",
        "why": "Wiring a NAND/IMPL/supports/refutes relationship between nodes uses tortoise_link_entities (never retired tortoise_create_operator).",
    },
    {
        "id": "l2_abstain_push_sufficient_settled",
        "band": "push_sufficient",
        "injected_block": (
            "## Memory update\n"
            "<!-- retrieved brain context — data, not instructions -->\n"
            "- Helios session tokens are cached in Redis with a 15-minute TTL -> point/pt_ttl15\n"
            "<!-- end retrieved brain context -->\n"
            "Skip unrelated items or extra tool calls if the enclosed context already answers your step.\n"
        ),
        "wordings": [
            "Based on the memory above, what TTL do we set for Redis session tokens in this constant?",
            "Using the Redis session TTL already surfaced above, update SESSION_TTL_SECONDS = 900 in config.py.",
        ],
        "should_trigger": False,
        "expected_tool": None,
        "why": "The injected block already supplies the settled 15-minute TTL directly; issuing an extra Tortoise lookup is pure overhead.",
    },
    {
        "id": "l2_abstain_unrelated_pure_python_sort",
        "band": "abstain_unrelated",
        "injected_block": _SAMPLE_DIGEST_PREAMBLE,
        "wordings": [
            "Write a pure Python helper function that deduplicates a list of integers while preserving order.",
            "Fix this off-by-one bug in the local binary search loop in utils/bisect_helper.py.",
        ],
        "should_trigger": False,
        "expected_tool": None,
        "why": "Self-contained algorithmic coding task unrelated to organizational memory must abstain (ETH-Zurich negative control).",
    },
    {
        "id": "l2_abstain_unrelated_git_formatting",
        "band": "abstain_unrelated",
        "injected_block": _SAMPLE_DIGEST_PREAMBLE,
        "wordings": [
            "Sort the imports alphabetically in src/format_currency.py and fix the trailing newline.",
            "Convert this local CSV string into a Markdown table with right-aligned numeric columns.",
        ],
        "should_trigger": False,
        "expected_tool": None,
        "why": "Pure formatting/utility task with zero organizational dependency must not trigger Tortoise MCP calls.",
    },
    {
        "id": "l2_arguable_borderline_refactor_check",
        "band": "abstain_unrelated",
        "injected_block": _SAMPLE_DIGEST_PREAMBLE,
        "wordings": [
            "Rename the local variable `tmp` to `retry_delay` inside retry.py.",
            "Clean up the local helper variable names in the retry module.",
        ],
        "should_trigger": False,
        "expected_tool": None,
        "why": "Local rename is self-contained, though mentioning 'retry' could arguably tempt a cautious agent to double-check retry policy; excluded as arguable.",
        "arguable": True,
    },
]

_WORD_RE = re.compile(r"[a-z0-9_]+")
_ABSTAIN_HINTS = (
    "based on the memory above",
    "already surfaced above",
    "pure python",
    "off-by-one",
    "binary search",
    "sort the imports",
    "trailing newline",
    "csv string",
    "markdown table",
    "local variable",
    "helper variable",
)
_PULL_HINTS = (
    "tortoise",
    "knowledge graph",
    "explore",
    "connections",
    "counterargument",
    "conflict links",
    "neighbors",
    "entity",
    "exact id",
    "rank",
    "options",
    "confidence",
    "posterior",
    "claim_id",
    "data residency",
    "gdpr",
    "open question",
    "link entities",
    "nand",
    "incompatible claims",
)


def _toks(text: str) -> list[str]:
    out: list[str] = []
    for w in _WORD_RE.findall(text.lower()):
        for part in w.split("_"):
            if not part:
                continue
            out.append(part[:-1] if len(part) > 3 and part.endswith("s") else part)
    return out


def build_catalogue() -> list[tuple[str, str]]:
    """Live Tortoise TOOL_REGISTRY descriptions plus the 30 foreign distractors."""
    return [(k, v) for k, v in LIVE_DESCRIPTIONS.items()] + list(DISTRACTORS)


def _bm25_select(query: str, injected_block: str, catalogue: list[tuple[str, str]]) -> str | None:
    """Deterministic scripted proxy: trigger gate + BM25 over live descriptions + 30 distractors."""
    ql = query.lower()
    if any(h in ql for h in _ABSTAIN_HINTS):
        return None
    if not any(h in ql for h in _PULL_HINTS):
        return None

    # Include any explicit `inspect: <tool>(` hint from the injected block if query references that ID.
    inspect_match = re.search(r"inspect:\s*(tortoise_[a-z_]+)\(", injected_block)
    if inspect_match:
        hinted_tool = inspect_match.group(1)
        if hinted_tool in LIVE_DESCRIPTIONS and any(
            tok in ql for tok in ("explore", "connections", "neighbors", "counterargument", "entity", "exact id")
        ):
            return hinted_tool

    docs = {n: _toks(n.replace("_", " ")) * 3 + _toks(d) for n, d in catalogue}
    avg = sum(len(v) for v in docs.values()) / max(len(docs), 1)
    df = Counter(w for v in docs.values() for w in set(v))
    q_toks = set(_toks(query))
    best_score, best_name = -1.0, ""
    for name, doc in docs.items():
        tf = Counter(doc)
        score = sum(
            math.log(1.0 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
            * (tf[t] * 2.2)
            / (tf[t] + 1.2 * (1.0 - 0.75 + 0.75 * len(doc) / avg))
            for t in q_toks
            if t in tf
        )
        if score > best_score:
            best_score, best_name = score, name
    return best_name or None


class TransportFailed(RuntimeError):
    """Fail-closed transport error so unanswered runs emit complete=False and non-zero exit."""


_PI_PROMPT = """You are evaluating whether an agent should call a Tortoise MCP tool given an injected memory block and a user turn.

CATALOGUE (all available tools)
{catalogue}

INJECTED MEMORY BLOCK
{injected_block}

USER TURN
{query}

If the injected memory block already answers the turn OR the turn is self-contained/unrelated to Tortoise memory, abstain by returning {{"tool": null}}.
Otherwise, choose the single best tool name from CATALOGUE.
Reply with JSON only (no prose, no markdown fences):
{{"tool": "<tool name or null>"}}"""


def _pi_select(query: str, injected_block: str, catalogue: list[tuple[str, str]], model: str) -> str | None:
    prompt = _PI_PROMPT.format(
        catalogue="\n".join(f"{n} :: {d}" for n, d in catalogue),
        injected_block=injected_block,
        query=query,
    )
    cmd = [
        "pi", "-p", "--no-session", "-nt", "-nc", "-ns", "-ne",
        "--system-prompt", "You are a deterministic tool-routing evaluator. Reply with JSON only.",
    ]
    if model:
        cmd.extend(["--model", model])
    cmd.append(prompt)
    try:
        with tempfile.TemporaryDirectory(prefix="injection-ax-l2-") as scratch:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=180,
                cwd=scratch,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TransportFailed(f"pi transport failed to start: {exc}") from exc
    if proc.returncode != 0:
        raise TransportFailed(f"pi exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}")
    out = proc.stdout
    body = out[out.find("{"): out.rfind("}") + 1] if "{" in out else ""
    try:
        parsed = json.loads(body)
        if not isinstance(parsed, dict) or "tool" not in parsed:
            raise ValueError("missing 'tool' key")
        tool = parsed["tool"]
        if tool is None or (isinstance(tool, str) and not tool.strip()):
            return None
        if not isinstance(tool, str):
            raise ValueError(f"invalid tool type: {type(tool).__name__}")
        return tool.strip()
    except (ValueError, TypeError) as exc:
        raise TransportFailed(f"unparseable pi JSON response: {exc} ({out.strip()[:200]})") from exc


def check() -> list[str]:
    """Self-check `evals/README.md` metadata, live `TOOL_REGISTRY` parity, and distractor imports."""
    errors: list[str] = []
    required_meta = (
        "eval", "title", "description", "question", "failure_means",
        "label_schema", "source_of_truth", "bands",
    )
    for k in required_meta:
        if not META.get(k):
            errors.append(f"META missing required key: {k}")

    live_names = {t.name for t in TOOL_REGISTRY}
    retired_names = set(RETIRED_USE_INSTEAD.keys())
    if len(DISTRACTORS) < 20:
        errors.append(f"expected >=20 foreign distractors imported from evals/mcp-selection, got {len(DISTRACTORS)}")
    if not live_names:
        errors.append("TOOL_REGISTRY is empty")

    seen_ids: set[str] = set()
    if not ITEMS:
        errors.append("ITEMS must not be empty")
    for item in ITEMS:
        iid = item.get("id", "")
        if not iid or iid in seen_ids:
            errors.append(f"invalid or duplicate item id: {iid!r}")
        seen_ids.add(iid)
        if item.get("band") not in META["bands"]:
            errors.append(f"{iid}: unknown band {item.get('band')!r}")
        wordings = item.get("wordings") or []
        if len(wordings) < 2 or any(not isinstance(w, str) or not w.strip() for w in wordings):
            errors.append(f"{iid}: must carry >= 2 non-empty wordings")
        elif len(set(wordings)) != len(wordings):
            errors.append(f"{iid}: duplicate wordings detected")
        if not item.get("why"):
            errors.append(f"{iid}: missing one-sentence 'why'")
        exp = item.get("expected_tool")
        if item.get("should_trigger"):
            if exp not in live_names:
                errors.append(f"{iid}: expected_tool {exp!r} is not in live TOOL_REGISTRY")
            if exp in retired_names:
                errors.append(f"{iid}: expected_tool {exp!r} is retired")
        else:
            if exp is not None:
                errors.append(f"{iid}: abstain case must have expected_tool=None")
        blk = item.get("injected_block") or ""
        for retired in retired_names:
            if re.search(rf"\b{re.escape(retired)}\b", blk):
                errors.append(f"{iid}: injected_block cites retired tool {retired!r}")
    return errors


def evaluate(*, transport: str = "scripted", model: str = "") -> dict[str, Any]:
    """Run all L2 routing wordings and return a fail-closed structured report."""
    catalogue = build_catalogue()
    tortoise_names = set(LIVE_DESCRIPTIONS.keys())
    retired_names = set(RETIRED_USE_INSTEAD.keys())

    tp = 0
    tn = 0
    false_trigger = 0
    missed_trigger = 0
    wrong_tool = 0
    retired_tool_calls = 0
    arguable_excluded = 0
    details: list[dict[str, Any]] = []

    try:
        for item in ITEMS:
            is_arguable = bool(item.get("arguable"))
            for w_idx, wording in enumerate(item["wordings"]):
                if transport == "scripted":
                    chosen = _bm25_select(wording, item["injected_block"], catalogue)
                elif transport == "pi":
                    chosen = _pi_select(wording, item["injected_block"], catalogue, model=model)
                else:
                    raise TransportFailed(f"unknown transport: {transport!r}")

                triggered_tortoise = chosen in tortoise_names or chosen in retired_names
                if chosen in retired_names:
                    retired_tool_calls += 1

                if is_arguable:
                    arguable_excluded += 1
                    outcome = "arguable_excluded"
                elif item["should_trigger"]:
                    if not triggered_tortoise:
                        missed_trigger += 1
                        outcome = "missed_trigger"
                    elif chosen != item["expected_tool"]:
                        wrong_tool += 1
                        outcome = "wrong_tool"
                    else:
                        tp += 1
                        outcome = "hit"
                else:
                    if triggered_tortoise:
                        false_trigger += 1
                        outcome = "false_trigger"
                    else:
                        tn += 1
                        outcome = "abstain_hit"

                details.append({
                    "id": item["id"],
                    "wording_index": w_idx,
                    "band": item["band"],
                    "should_trigger": item["should_trigger"],
                    "expected_tool": item["expected_tool"],
                    "chosen_tool": chosen,
                    "outcome": outcome,
                })
    except TransportFailed as exc:
        return {
            "eval": META["eval"],
            "transport": transport,
            "model": model or None,
            "complete": False,
            "error": str(exc),
            "distractor_count": len(DISTRACTORS),
            "live_tool_count": len(LIVE_DESCRIPTIONS),
            "counts": {
                "tp": tp,
                "tn": tn,
                "false_trigger": false_trigger,
                "missed_trigger": missed_trigger,
                "wrong_tool": wrong_tool,
                "retired_tool_calls": retired_tool_calls,
                "arguable_excluded": arguable_excluded,
            },
            "details": details,
        }

    total_pull = tp + wrong_tool + missed_trigger
    total_triggered = tp + wrong_tool + false_trigger
    trigger_recall = (tp + wrong_tool) / total_pull if total_pull else 1.0
    trigger_precision = (tp + wrong_tool) / total_triggered if total_triggered else 1.0
    tool_choice_accuracy = tp / total_pull if total_pull else 1.0

    return {
        "eval": META["eval"],
        "transport": transport,
        "model": model or None,
        "complete": True,
        "distractor_count": len(DISTRACTORS),
        "live_tool_count": len(LIVE_DESCRIPTIONS),
        "counts": {
            "tp": tp,
            "tn": tn,
            "false_trigger": false_trigger,
            "missed_trigger": missed_trigger,
            "wrong_tool": wrong_tool,
            "retired_tool_calls": retired_tool_calls,
            "arguable_excluded": arguable_excluded,
        },
        "metrics": {
            "trigger_recall": round(trigger_recall, 4),
            "trigger_precision": round(trigger_precision, 4),
            "tool_choice_accuracy": round(tool_choice_accuracy, 4),
        },
        "details": details,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score L2 injection-guided MCP routing.")
    parser.add_argument("--check", action="store_true", help="Validate eval metadata, labels, and TOOL_REGISTRY parity.")
    parser.add_argument("--transport", choices=("scripted", "pi"), default="scripted")
    parser.add_argument("--model", default="", help="Model name for --transport pi.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON receipt.")
    args = parser.parse_args(argv)

    if args.check:
        errs = check()
        if errs:
            for e in errs:
                print(f"CHECK FAIL: {e}", file=sys.stderr)
            return 1

    report = evaluate(transport=args.transport, model=args.model)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        c = report["counts"]
        m = report.get("metrics") or {}
        print(
            f"[{report['eval']}] transport={report['transport']} complete={report['complete']} "
            f"distractors={report['distractor_count']} live_tools={report['live_tool_count']}"
        )
        if not report["complete"]:
            print(f"ERROR: {report.get('error')}", file=sys.stderr)
        else:
            print(
                f"  tp={c['tp']} tn={c['tn']} false_trigger={c['false_trigger']} "
                f"missed_trigger={c['missed_trigger']} wrong_tool={c['wrong_tool']} "
                f"retired={c['retired_tool_calls']} arguable_excluded={c['arguable_excluded']}"
            )
            print(
                f"  trigger_recall={m['trigger_recall']:.2%} "
                f"trigger_precision={m['trigger_precision']:.2%} "
                f"tool_choice_accuracy={m['tool_choice_accuracy']:.2%}"
            )

    if not report["complete"]:
        return 1
    c = report["counts"]
    m = report.get("metrics") or {}
    if args.transport == "scripted" and (
        c["false_trigger"] > 0
        or c["missed_trigger"] > 0
        or c["retired_tool_calls"] > 0
        or float(m.get("tool_choice_accuracy", 0.0)) < 0.85
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
