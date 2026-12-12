# `evals/injection-ax/` — World-Model Injection AX & Two-Speed Evaluation Ladder

Evaluates whether Tortoise's automatic memory injection improves real multi-turn coding and planning decisions without context rot, noisy-graph leakage, retired tool drift, or excess token/tool overhead (`daniel-ospina/tortoise#15915`).

## Two-Speed Architecture

| Speed | Instrument | Cost / Runtime | Where It Runs | Question |
|---|---|---|---|---|
| **Speed 1 (`E0`)** | `tests/test_injection_ax_gate.py` + `evals/injection-ax/e0_cases.py` + `l2_routing.py --check --transport scripted` | `$0` / `<30s` | PR CI `core` (`config/ci-surfaces.yml`) | Do shipped read, gating, ranking, rendering, continuity, Arm 1, and routing contracts hold on both clean and `CURATION-11469` noisy graphs? |
| **Speed 2 (`E2`/`E4`)** | `l2_routing.py --transport pi` + `l3_outcomes.py` + `verdict.py` (`#15950`) | Scheduled / release | `.github/workflows/injection-eval-ladder.yml` | Does `Arm 2 (SessionStart + Multi-Turn Push)` beat `Arm 1 (SessionStart-only + MCP Pull)` and `Arm 0 (No Memory)` on coding, planning, and negative-control tasks? |
| **Cadenced (`E1`)** | `e1_coordination.py` + `fixtures/e1_sor_scenarios.json` (`#15951`) | Nightly / milestone | `.github/workflows/injection-eval-ladder.yml` | Does proactive shared-graph push reduce duplicate work and catch mid-flight peer clashes alongside mocked GitHub/Linear SoR? |

## Running Speed 1 Locally

```bash
# Merge-gating PR CI gate (core surface, <30s, $0)
TORTOISE_TEST_CARVE_OUT=1 pytest -q tests/test_injection_ax_gate.py

# Deterministic L2 routing self-check + BM25 proxy ($0)
python3 evals/injection-ax/l2_routing.py --check --transport scripted

# Live LLM L2 routing (graded, requires `pi` CLI)
python3 evals/injection-ax/l2_routing.py --transport pi --json

# Speed-2 L3 4-arm paired counterfactual suite & Loop-3 #15816 verdict
python3 evals/injection-ax/l3_outcomes.py --check
python3 evals/injection-ax/l3_outcomes.py --transport scripted --json > /tmp/l3.json
python3 evals/injection-ax/verdict.py --current /tmp/l3.json

# Cadenced E1 shared-graph multi-agent coordination rung
python3 evals/injection-ax/e1_coordination.py --check
python3 evals/injection-ax/e1_coordination.py --transport scripted --json
```

## Fixtures & Tracked `#15909`/`#15903` Swap Trigger

- `fixtures/clean_world.json`: Well-curated coding + planning organizational world model (goals, concluded decisions, `Beta(15, 15)` active-NAND disputes, `Beta(2.625, 2.625)` boundary, tradeoffs with mitigations, `draft`/closed exclusions, and `MemoryDojo` adversarial injection payloads).
- `fixtures/noisy_curation_11469.json`: Deterministic fallback fixture modeling `CURATION-11469` + `live-v4` distributions (unclassified `ep_state: "absent"` bulk, bare noun-phrase `:Object` bulk, `live`+`draft` duplicates, and `#14911` unmeasured NAND storms). Carries explicit `swap_trigger` metadata to replace with a live consolidated snapshot once `#15909` and `#15903` close.
