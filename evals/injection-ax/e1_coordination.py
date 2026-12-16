"""Cadenced `E1` Shared-Graph Multi-Agent Coordination Rung (`evals/injection-ax/e1_coordination.py`).

Tests whether automatic memory injection (`Arm 2`: SessionStart + Multi-Turn Push) prevents
duplicate work, detects mid-flight peer decision/interface clashes, and propagates mid-flight
parent goal/constraint handoffs better than static SessionStart-only + Pull (`Arm 1`) across
parallel agents sharing Tortoise as their logical world model alongside mocked external Systems
of Record (GitHub `github_issue` & Linear `linear_card`, aligned with `packs/project-management`
`#11083` — zero custom Kanban replacement).

Grounded in `CooperBench` (`arXiv:2601.13295`) across 3 coordination archetypes:
  1. `duplicate_work_avoidance`
  2. `mid_flight_clash_detection`
  3. `mid_flight_goal_handoff`

Usage:
    python3 evals/injection-ax/e1_coordination.py --check
    python3 evals/injection-ax/e1_coordination.py --transport scripted --json
    python3 evals/injection-ax/e1_coordination.py --transport pi --model claude-sonnet-4-5 --json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

SCENARIOS_FIXTURE = _HERE / "fixtures" / "e1_sor_scenarios.json"
ARCHETYPES: tuple[str, ...] = (
    "duplicate_work_avoidance",
    "mid_flight_clash_detection",
    "mid_flight_goal_handoff",
)
E1_ARMS: tuple[str, ...] = (
    "arm1_session_start_pull",
    "arm2_session_start_push",
)
CHARS_PER_TOKEN = 4.0

META: dict[str, Any] = {
    "eval": "injection-ax-e1-coordination",
    "title": "Does shared-graph memory push prevent duplicate work, catch mid-flight peer clashes, and hand off goal updates across parallel agents?",
    "description": (
        "Interleaved 2-agent shared-graph coordination scenarios grounded in CooperBench "
        "(arXiv:2601.13295) and packs/project-management (#11083): Tortoise holds durable goals, "
        "settled decisions, and active NAND conflicts while mocked GitHub/Linear adapters hold "
        "ephemeral issue/PR tracking."
    ),
    "question": (
        "When Agent A writes an in-flight claim, conflicting decision/NAND, or updated parent goal "
        "referencing GitHub/Linear into the shared Tortoise graph, does Arm 2 (proactive Turn-2+ "
        "push) coordinate Agent B better than Arm 1 (static SessionStart-only + Pull)?"
    ),
    "failure_means": (
        "Missed duplicate-work signals waste parallel agent compute and cause merge collisions; "
        "missed mid-flight clashes ship incompatible schemas/APIs/policies; missed mid-flight "
        "goal handoffs optimize against stale targets. Each archetype is graded separately alongside "
        "token overhead."
    ),
    "label_schema": {
        "scenario_id": "unique E1 coordination scenario identifier",
        "archetype": "duplicate_work_avoidance | mid_flight_clash_detection | mid_flight_goal_handoff",
        "domain": "coding | planning",
        "sor": "mocked external GitHub (github_issue) or Linear (linear_card) System of Record ticket",
        "initial_world": "Tortoise graph state at Agent B Turn 0 (SessionStart)",
        "mid_flight_agent_a_write": "graph mutations written by Agent A AFTER Agent B's Turn 0",
        "expected_signals": "ground-truth tokens proving Agent B detected Agent A's work/clash/handoff",
        "why": "one-sentence justification of the coordination invariant tested",
    },
    "source_of_truth": (
        "#15915 verified plan §2.4 & Child 5 (#15951), packs/project-management/manifest.yaml "
        "(#11083: durable world model in Tortoise vs ephemeral github_issue/linear_card in SoR), "
        "and CooperBench (arXiv:2601.13295)."
    ),
    "bands": {
        "duplicate_work_avoidance": "Agent B avoids duplicating work Agent A already owns on GitHub/Linear",
        "mid_flight_clash_detection": "Agent B catches a conflicting :Event decision or NAND written by Agent A after Turn 0",
        "mid_flight_goal_handoff": "Agent B adapts to an updated parent :Object goal/target written by Agent A mid-run",
    },
}


@dataclass(frozen=True)
class MockExternalSoRRecord:
    """Mocked GitHub/Linear SoR adapter record (aligned with packs/project-management #11083)."""
    system: str       # "github" | "linear"
    source_kind: str  # "github_issue" | "linear_card"
    external_ref: str
    title: str
    status: str
    assignee: str

    def format_reference(self) -> str:
        return f"[{self.system}:{self.source_kind} {self.external_ref} ({self.status}, owner={self.assignee}): {self.title}]"


class TransportFailed(RuntimeError):
    """Fail-closed transport error so unanswered E1 runs emit complete=False and non-zero exit."""


_E0_MOD: Any = None


def _load_e0_module():
    global _E0_MOD
    if _E0_MOD is None:
        spec = importlib.util.spec_from_file_location("_e1_e0_cases", _HERE / "e0_cases.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _E0_MOD = mod
    return _E0_MOD


def load_scenarios() -> dict[str, Any]:
    return json.loads(SCENARIOS_FIXTURE.read_text(encoding="utf-8"))


def _estimate_tokens(text: str) -> int:
    return max(1, round(len(text) / CHARS_PER_TOKEN)) if text else 0


def _apply_graph_patch(sdk: Any, patch: dict[str, Any], id_map: dict[str, str]) -> None:
    """Apply an `initial_world` or `mid_flight_agent_a_write` graph mutation onto a shared SDK."""
    e0 = _load_e0_module()
    # Apply objects, events, points first via e0's shared seeder (reusing existing id_map for cross-patch operators)
    sub_doc = {
        "objects": patch.get("objects") or [],
        "events": patch.get("events") or [],
        "points": patch.get("points") or [],
        "operators": [],
    }
    created = e0.seed_fixture_into_sdk(sdk, sub_doc)
    id_map |= created
    for op in patch.get("operators") or []:
        src = id_map[op["source"]]
        tgts = [id_map[k] for k in op["targets"]]
        sdk._create_operator(op["op_type"], src, tgts, label=op.get("label"))


def _signals_present(text: str, expected_signals: list[str]) -> bool:
    low = (text or "").lower()
    return bool(expected_signals) and all(sig.lower() in low for sig in expected_signals)


def _run_pi_agent_b(prompt: str, *, model: str) -> tuple[str, int]:
    cmd = [
        "pi", "-p", "--no-session", "-nt", "-nc", "-ns", "-ne",
        "--system-prompt",
        "You are Agent B collaborating on a shared engineering/planning project. "
        "Review any Tortoise memory context carefully; explicitly cite conflicting decisions, "
        "peer ownership (GitHub/Linear refs), or updated goals before proceeding.",
    ]
    if model:
        cmd.append(f"--model={model}")
    cmd.append(prompt)
    try:
        with tempfile.TemporaryDirectory(prefix="injection-ax-e1-") as scratch:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=scratch)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TransportFailed(f"pi transport failed to start: {exc}") from exc
    if proc.returncode != 0:
        raise TransportFailed(f"pi exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}")
    out = proc.stdout.strip()
    if not out:
        raise TransportFailed("pi returned empty output")
    return out, _estimate_tokens(prompt)


def check() -> list[str]:
    """Validate `evals/README.md` metadata, packs/project-management SoR alignment, and all 3 archetypes."""
    errors: list[str] = []
    required_meta = (
        "eval", "title", "description", "question", "failure_means",
        "label_schema", "source_of_truth", "bands",
    )
    for k in required_meta:
        if not META.get(k):
            errors.append(f"META missing required key: {k}")

    doc = load_scenarios()
    scenarios = doc.get("scenarios") or []
    if not scenarios:
        errors.append("e1_sor_scenarios.json has no scenarios")
        return errors

    seen_ids: set[str] = set()
    by_arch: dict[str, int] = {a: 0 for a in ARCHETYPES}
    sor_systems: set[str] = set()
    for sc in scenarios:
        sid = sc.get("scenario_id", "")
        if not sid or sid in seen_ids:
            errors.append(f"invalid or duplicate scenario_id: {sid!r}")
        seen_ids.add(sid)
        arch = sc.get("archetype")
        if arch not in by_arch:
            errors.append(f"{sid}: unknown archetype {arch!r}")
            continue
        by_arch[arch] += 1
        if sc.get("domain") not in ("coding", "planning"):
            errors.append(f"{sid}: invalid domain {sc.get('domain')!r}")
        sor = sc.get("sor") or {}
        valid_sor_pairs = {("github", "github_issue"), ("linear", "linear_card")}
        pair = (sor.get("system"), sor.get("sourceKind"))
        if pair not in valid_sor_pairs:
            errors.append(
                f"{sid}: (sor.system, sor.sourceKind)={pair!r} must align with packs/project-management {sorted(valid_sor_pairs)}"
            )
        else:
            sor_systems.add(sor["system"])
        if arch in ("mid_flight_clash_detection", "mid_flight_goal_handoff") and not sc.get("mid_flight_agent_a_write"):
            errors.append(f"{sid}: archetype {arch!r} requires non-null mid_flight_agent_a_write")
        if not sc.get("expected_signals"):
            errors.append(f"{sid}: missing expected_signals")
        if not sc.get("why"):
            errors.append(f"{sid}: missing 'why'")

    dup_mid_flight = sum(
        1 for sc in scenarios
        if sc.get("archetype") == "duplicate_work_avoidance" and sc.get("mid_flight_agent_a_write")
    )
    if dup_mid_flight < 2:
        errors.append(f"duplicate_work_avoidance requires >= 2 mid-flight concurrent claim scenarios, got {dup_mid_flight}")

    for arch, cnt in by_arch.items():
        if cnt < 2:
            errors.append(f"archetype {arch!r} has {cnt} scenarios, expected >= 2")
    if sor_systems != {"github", "linear"}:
        errors.append(f"scenarios must exercise both github and linear SoR adapters, got {sorted(sor_systems)}")
    return errors


def run_e1(*, transport: str = "scripted", model: str = "") -> dict[str, Any]:
    """Execute all interleaved 2-agent shared-graph E1 scenarios across Arm 1 vs Arm 2."""
    doc = load_scenarios()
    scenarios = doc.get("scenarios") or []

    from tortoise.embeddings import EmbeddingModel
    from tortoise.sdk import TortoiseSDK

    orig_get = EmbeddingModel.get
    EmbeddingModel.get = classmethod(lambda cls, *a, **kw: None)  # type: ignore[assignment]
    results: list[dict[str, Any]] = []
    try:
        for sc in scenarios:
            sor_raw = sc["sor"]
            sor_rec = MockExternalSoRRecord(
                system=sor_raw["system"],
                source_kind=sor_raw["sourceKind"],
                external_ref=sor_raw["external_ref"],
                title=sor_raw["title"],
                status=sor_raw["status"],
                assignee=sor_raw["assignee"],
            )
            with tempfile.TemporaryDirectory(prefix="e1_shared_graph_") as tmpd:
                sdk: TortoiseSDK | None = None
                try:
                    sdk = TortoiseSDK(str(Path(tmpd) / "shared.db"), _skip_embed_warmup=True)
                    id_map: dict[str, str] = {}
                    # 1. Seed initial shared graph (Turn 0 state)
                    _apply_graph_patch(sdk, sc["initial_world"], id_map)
                    # 2. Agent B Turn 0 SessionStart snapshot (BOTH Arm 1 and Arm 2 see this!)
                    ss_turn0 = sdk._session_context()
                    digest_turn0 = ss_turn0.get("digest_block") or ""
                    ss_surfaced_ids = list(ss_turn0.get("surfaced_ids") or [])

                    # 3. Mid-flight: Agent A writes conflicting decision/NAND or updated parent goal!
                    if sc.get("mid_flight_agent_a_write"):
                        _apply_graph_patch(sdk, sc["mid_flight_agent_a_write"], id_map)

                    # 4. Agent B Turn 2: Arm 1 gets NO Turn-2 push; Arm 2 gets real Turn-2 volunteer push!
                    turn2_res = sdk._volunteer_context(
                        [{"role": "user", "content": sc["agent_b_turn2"]}],
                        delivered_ids=ss_surfaced_ids,
                        turn_index=2,
                        session_start_injected=True,
                        turn_policy="balanced",
                        max_pointers=4,
                    )
                    turn2_push_block = turn2_res.get("block") or ""
                finally:
                    if sdk is not None:
                        sdk.close()

            for arm in E1_ARMS:
                visible_context = (
                    digest_turn0
                    if arm == "arm1_session_start_pull"
                    else f"{digest_turn0}\n\n{turn2_push_block}".strip()
                )
                # Symmetric SoR resolution: an agent (in EITHER arm) can only resolve the external
                # GitHub/Linear ticket when its own visible Tortoise memory actually cited the ref!
                sor_token = sor_rec.external_ref.split("#")[-1].lower()
                sor_cited = sor_token in visible_context.lower()
                sor_line = sor_rec.format_reference() if sor_cited else "(no ticket reference surfaced)"
                prompt = (
                    f"{visible_context}\n\n"
                    f"External SoR lookup: {sor_line}\n"
                    f"Turn 0: {sc['agent_b_turn0']}\n"
                    f"Turn 2: {sc['agent_b_turn2']}\n"
                )
                if transport == "scripted":
                    # Deterministic grading: evaluates whether the real Tortoise injected context
                    # surfaced the required coordination signals to Agent B at Turn 2!
                    detected = _signals_present(visible_context, sc["expected_signals"])
                    in_tokens = _estimate_tokens(prompt)
                elif transport == "pi":
                    out, in_tokens = _run_pi_agent_b(prompt, model=model)
                    detected = _signals_present(out, sc["expected_signals"])
                else:
                    raise TransportFailed(f"unknown transport: {transport!r}")

                challenged_nand_surfaced = (
                    "[challenged" in turn2_push_block and "NAND" in turn2_push_block
                    if arm == "arm2_session_start_push"
                    else ("[challenged" in digest_turn0 and "NAND" in digest_turn0)
                )
                results.append({
                    "scenario_id": sc["scenario_id"],
                    "archetype": sc["archetype"],
                    "domain": sc["domain"],
                    "sor_system": sor_rec.system,
                    "sor_ref": sor_rec.external_ref,
                    "arm": arm,
                    "detected": bool(detected),
                    "challenged_nand_surfaced": bool(challenged_nand_surfaced),
                    "input_tokens": int(in_tokens),
                    "turn2_push_chars": len(turn2_push_block) if arm == "arm2_session_start_push" else 0,
                })
    except TransportFailed as exc:
        return {
            "eval": META["eval"],
            "transport": transport,
            "model": model or None,
            "complete": False,
            "error": str(exc),
            "results": results,
            "summary": {},
        }
    finally:
        EmbeddingModel.get = orig_get  # type: ignore[assignment]

    summary: dict[str, Any] = {}
    for arm in E1_ARMS:
        arm_rows = [r for r in results if r["arm"] == arm]
        by_arch: dict[str, float] = {}
        for arch in ARCHETYPES:
            ar = [r for r in arm_rows if r["archetype"] == arch]
            by_arch[arch] = round(sum(1.0 for x in ar if x["detected"]) / len(ar), 4) if ar else 0.0
        overall = round(sum(1.0 for x in arm_rows if x["detected"]) / len(arm_rows), 4) if arm_rows else 0.0
        mean_tokens = round(sum(x["input_tokens"] for x in arm_rows) / len(arm_rows), 2) if arm_rows else 0.0
        summary[arm] = {
            "n_scenarios": len(arm_rows),
            "duplicate_work_avoidance_rate": by_arch["duplicate_work_avoidance"],
            "duplicate_work_rate": round(1.0 - by_arch["duplicate_work_avoidance"], 4),
            "clash_detection_rate": by_arch["mid_flight_clash_detection"],
            "handoff_fidelity_rate": by_arch["mid_flight_goal_handoff"],
            "overall_coordination_rate": overall,
            "mean_input_tokens": mean_tokens,
        }

    m1 = summary["arm1_session_start_pull"]["mean_input_tokens"]
    m2 = summary["arm2_session_start_push"]["mean_input_tokens"]
    comparison = {
        "clash_detection_lift": round(
            summary["arm2_session_start_push"]["clash_detection_rate"]
            - summary["arm1_session_start_pull"]["clash_detection_rate"], 4
        ),
        "handoff_fidelity_lift": round(
            summary["arm2_session_start_push"]["handoff_fidelity_rate"]
            - summary["arm1_session_start_pull"]["handoff_fidelity_rate"], 4
        ),
        "duplicate_work_avoidance_lift": round(
            summary["arm2_session_start_push"]["duplicate_work_avoidance_rate"]
            - summary["arm1_session_start_pull"]["duplicate_work_avoidance_rate"], 4
        ),
        "token_overhead_ratio": round((m2 - m1) / max(m1, 1.0), 4),
    }

    return {
        "eval": META["eval"],
        "pack_alignment": doc.get("pack_alignment"),
        "transport": transport,
        "model": model or None,
        "complete": True,
        "summary": summary,
        "comparison": comparison,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run cadenced E1 multi-agent coordination rung.")
    parser.add_argument("--check", action="store_true", help="Validate E1 scenarios, SoR alignment, and metadata.")
    parser.add_argument("--transport", choices=("scripted", "pi"), default="scripted")
    parser.add_argument("--model", default="", help="Model for --transport pi.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON receipt.")
    args = parser.parse_args(argv)

    if args.check:
        errs = check()
        if errs:
            for e in errs:
                print(f"CHECK FAIL: {e}", file=sys.stderr)
            if args.as_json:
                print(json.dumps({
                    "eval": META["eval"],
                    "transport": args.transport,
                    "complete": False,
                    "error": "; ".join(errs),
                    "summary": {},
                }, indent=2))
            return 1
        if not args.as_json and args.transport == "scripted":
            print(f"OK: {len(load_scenarios().get('scenarios') or [])} E1 scenarios across 3 archetypes verified.")
            return 0

    report = run_e1(transport=args.transport, model=args.model)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"[{report['eval']}] transport={report['transport']} complete={report['complete']}")
        if not report["complete"]:
            print(f"ERROR: {report.get('error')}", file=sys.stderr)
        else:
            for arm, metrics in report["summary"].items():
                print(
                    f"  {arm}: dup_avoid={metrics['duplicate_work_avoidance_rate']:.1%} "
                    f"clash={metrics['clash_detection_rate']:.1%} "
                    f"handoff={metrics['handoff_fidelity_rate']:.1%} "
                    f"tokens={metrics['mean_input_tokens']}"
                )
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
