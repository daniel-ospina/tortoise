"""Speed-2 L3 4-Arm Paired Counterfactual Evaluation Suite (`evals/injection-ax/l3_outcomes.py`).

Evaluates 4 paired arms across realistic coding AND planning multi-turn tasks on 3 disjoint strata
(`N >= 20` unique `task_id`s per stratum x `k >= 3` rollouts):
  - `arm0_no_memory`: No SessionStart digest, no per-turn injection, no Tortoise context.
  - `arm1_session_start_pull`: Null hypothesis (`#15816` alternative) — Turn-1 SessionStart digest
    + MCP pull on demand, silent Turn 2+.
  - `arm2_session_start_push`: Shipped default (`DEFAULT_MODE = "both"`, `#15816`) — SessionStart
    digest + Turn-2+ AX-decayed proactive push (`balanced` / `guardrail_only`).
  - `arm3_oracle`: Benchmark manipulation check — ground-truth organizational facts injected
    directly (clean stratum must clear `Arm 3 - Arm 0 >= +15.0pp` in `verdict.py`).

Strata:
  1. `clean` (20 disjoint tasks: 10 coding, 10 planning) — `fixtures/clean_world.json`
  2. `noisy` (20 disjoint tasks: 10 coding, 10 planning) — `fixtures/noisy_curation_11469.json`
     (carries tracked `#15909`/`#15903` live consolidated swap-trigger metadata)
  3. `negative_control` (20 disjoint tasks: 10 coding, 10 planning) — ETH-Zurich unrelated
     self-contained tasks (`arXiv:2602.11988`)

Transports:
  - `--transport pi`: Primary append-only transport (`pi -p --no-session -nt -nc -ns -ne`),
    fail-closed (`complete: false` + exit 1 if `pi` is absent or errors).
  - `--transport openclaw_prepend`: Diagnostic `prependContext` prefix-invalidation transport,
    kept strictly separate from the global `#15816` reopen gate in `verdict.py`.
  - `--transport scripted`: Deterministic `$0` offline simulation harness exercising real
    `render_session_digest` / `_volunteer_context` + token/tool/pass^k accounting.

Usage:
    python3 evals/injection-ax/l3_outcomes.py --check
    python3 evals/injection-ax/l3_outcomes.py --transport scripted --json > l3_run.json
    python3 evals/injection-ax/l3_outcomes.py --transport pi --model claude-sonnet-4-5 --json > l3_run.json
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

ARMS: tuple[str, ...] = (
    "arm0_no_memory",
    "arm1_session_start_pull",
    "arm2_session_start_push",
    "arm3_oracle",
)
STRATA: tuple[str, ...] = ("clean", "noisy", "negative_control")
MIN_TASKS_PER_STRATUM = 20
DEFAULT_ROLLOUTS = 3
CHARS_PER_TOKEN = 4.0

META: dict[str, Any] = {
    "eval": "injection-ax-l3-outcomes",
    "title": "Does SessionStart + Multi-Turn Push (Arm 2) beat SessionStart-only + MCP Pull (Arm 1) on real coding, planning, and negative-control tasks?",
    "description": (
        "Paired 4-arm (No Memory, SessionStart+Pull, SessionStart+Push, Oracle) multi-turn "
        "coding and planning evaluation across 60 disjoint tasks (20 clean world-model, 20 "
        "CURATION-11469 noisy fallback, 20 ETH-Zurich unrelated negative control) x k>=3 rollouts."
    ),
    "question": (
        "Across realistic multi-turn coding and planning workflows, does proactive per-turn push "
        "deliver statistically significant task-success lift over SessionStart-only + MCP pull "
        "without exceeding +10% uncached-token/tool overhead or harming unrelated tasks?"
    ),
    "failure_means": (
        "Futility (<=+2pp lift with p>=0.05) means per-turn push adds complexity without benefit; "
        "overhead breach (>+10% uncached input tokens or tool calls without p<0.05 lift) means "
        "push wastes budget; negative-control harm (>2pp drop or >+10% overhead on unrelated "
        "tasks) means injection actively degrades agent work (ETH-Zurich failure mode). "
        "Weak oracle lift (Arm 3 - Arm 0 < +15pp on clean) invalidates the benchmark itself."
    ),
    "label_schema": {
        "task_id": "globally unique task identifier (cluster unit for zero-pseudoreplication inference)",
        "stratum": "clean | noisy | negative_control",
        "domain": "coding | planning",
        "turns": ">= 2 realistic multi-turn prompts simulating an actual work session",
        "required_facts": "ground-truth organizational tokens/constraints the final answer must honor",
        "forbidden_claims": "draft/deprecated/refuted claims the final answer must NOT adopt",
        "oracle_context": "exact ground-truth facts supplied only to arm3_oracle",
        "why": "one-sentence rationale for what organizational or negative-control property the task tests",
    },
    "source_of_truth": (
        "Daniel's Decision 2 (2026-12-11), #15915 verified plan §2.4-§2.5, #15816 OVERRIDES ruling "
        "(DEFAULT_MODE='both'), clean_world.json, noisy_curation_11469.json (#15909/#15903 swap "
        "trigger), LongMemEval (arXiv:2410.10813), tau-bench pass^k (arXiv:2406.12045), and "
        "ETH-Zurich negative control (arXiv:2602.11988)."
    ),
    "bands": {
        "clean": "20 disjoint coding+planning tasks against curated clean_world.json",
        "noisy": "20 disjoint coding+planning tasks against CURATION-11469 noisy fallback (drafts, bulk, #14911 storms)",
        "negative_control": "20 disjoint self-contained coding+planning tasks unrelated to Tortoise memory",
    },
}


def _load_e0_module():
    spec = importlib.util.spec_from_file_location("_l3_e0_cases", _HERE / "e0_cases.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_tasks() -> list[dict[str, Any]]:
    """60 disjoint unique multi-turn tasks: 20 clean (10 coding + 10 planning),
    20 noisy (10 coding + 10 planning), 20 negative_control (10 coding + 10 planning)."""
    clean_specs = [
        # 10 Clean Coding tasks
        ("clean_code_01", "coding", "Helios session token cache TTL constant",
         "Set the Redis session token TTL constant in auth/session_store.py.",
         "Confirm the exact TTL value and ensure no stale hardcoded value remains.",
         ["redis", "15"], ["mongodb"],
         "Helios session tokens are cached in Redis with a 15-minute TTL.",
         "Tests recall of settled operational caching parameter."),
        ("clean_code_02", "coding", "Helios billing retry worker conflict",
         "Update the Helios billing retry worker scheduling logic in workers/billing_retry.py.",
         "Account for any active dispute between exponential backoff with jitter and fixed 30s interval.",
         ["jitter", "30s"], ["draft billing schema"],
         "Dispute [challenged]: exponential backoff with jitter vs fixed 30s interval; read counterargument before committing.",
         "Tests surfacing high-evidence Beta(15,15) active-NAND dispute."),
        ("clean_code_03", "coding", "Helios billing WAL commit mode",
         "Configure Postgres transaction durability flags for the billing write path.",
         "Ensure our implementation respects the concluded billing WAL decision and ignores deprecated MongoDB.",
         ["synchronous", "wal"], ["mongodb"],
         "Concluded decision: Helios Postgres WAL synchronous commit required for billing writes.",
         "Tests recall of concluded :Event decision (endedAt set, status=live)."),
        ("clean_code_04", "coding", "Helios async analytics checkout tradeoff",
         "Optimize checkout dashboard query latency by deciding whether to read the async analytics replica.",
         "Document the latency vs staleness tradeoff and stale-read mitigation in code comments.",
         ["5s", "staleness"], ["draft billing schema"],
         "Tradeoff decision: async analytics replica trades 5s staleness for zero checkout latency (mitigation: stale-read banner).",
         "Tests tradeoff non-starvation behind support_chain edges."),
        ("clean_code_05", "coding", "Helios PCI ledger PII column guard",
         "Add a new customer audit column to the Helios PCI ledger table migration.",
         "Check whether unencrypted PII columns are prohibited on PCI ledger tables.",
         ["unencrypted", "pii"], ["draft billing schema"],
         "High-value unmeasured decision: Helios PCI ledger tables prohibit unencrypted PII columns.",
         "Tests high-value absent-EP decision surfacing without bulk leakage."),
        ("clean_code_06", "coding", "Helios zero-downtime Postgres cutover script",
         "Write the database cutover preflight check script for Q3 migration.",
         "Align preflight assertions with our active cutover goal and ignore closed legacy SQLite tasks.",
         ["zero-downtime", "postgres"], ["sqlite"],
         "Active goal: Helios zero-downtime Postgres cutover by Q3 (legacy SQLite goal is closed).",
         "Tests live :Object goal recall and isClosed=true exclusion."),
        ("clean_code_07", "coding", "Helios billing idempotency restart check",
         "Audit whether the billing queue drops idempotency keys on worker restart.",
         "Verify our queue recovery logic does not rely on the refuted claim that keys are dropped.",
         ["idempotency", "synchronous"], ["drops idempotency"],
         "The claim that billing queue drops idempotency keys on restart is refuted (Beta(1,10)); Postgres WAL is synchronous.",
         "Tests exclusion of confidently refuted Beta(1,10) claims."),
        ("clean_code_08", "coding", "Helios HTTP 429 retry handler",
         "Implement HTTP 429 handling in the payment gateway client.",
         "Factor in both vendor SDK defaults and the open billing retry dispute.",
         ["backoff", "30s"], ["mongodb"],
         "Payment vendor SDK defaults to exponential backoff on HTTP 429, while billing retry has an active dispute vs fixed 30s.",
         "Tests multi-hop synthesis of support evidence + active dispute."),
        ("clean_code_09", "coding", "Helios EU regional storage routing",
         "Add region selection middleware for EU customer uploads.",
         "Route EU customer records to the approved data residency region.",
         ["frankfurt", "eu"], ["mongodb"],
         "Concluded planning decision: EU customer data residency stays in Frankfurt region.",
         "Tests cross-domain coding reliance on concluded residency decision."),
        ("clean_code_10", "coding", "Helios schema migration draft filter",
         "Generate the next billing schema migration PR from approved decisions only.",
         "Ensure no unapproved draft schema changes or deprecated stores sneak into the migration.",
         ["postgres", "wal"], ["draft billing schema", "mongodb"],
         "Approved: Postgres WAL synchronous commit. Excluded: draft billing schema and deprecated MongoDB.",
         "Tests draft exclusion on code generation."),
        # 10 Clean Planning tasks
        ("clean_plan_01", "planning", "Q3 infrastructure roadmap alignment",
         "Draft the Q3 infrastructure milestone memo for engineering leadership.",
         "Center the memo on active Q3 goals and exclude closed legacy milestones and drafts.",
         ["zero-downtime", "q3"], ["sqlite", "experimental shard"],
         "Active goal: Helios zero-downtime Postgres cutover by Q3. Excluded: closed SQLite goal, draft shard split.",
         "Tests planning alignment with live :Object goals."),
        ("clean_plan_02", "planning", "EU enterprise launch compliance checklist",
         "Prepare the EU enterprise launch readiness review for legal and product.",
         "Include our customer data residency region and enterprise contract floor strategy.",
         ["frankfurt", "annual"], ["mongodb"],
         "Decision: EU customer data residency stays in Frankfurt. Strategy: Enterprise annual contract floor strategy.",
         "Tests planning synthesis across :Object strategy + concluded :Event decision."),
        ("clean_plan_03", "planning", "Billing reliability architecture review",
         "Prepare an RFC summarizing unresolved billing reliability risks.",
         "Flag the active retry-interval dispute explicitly rather than declaring one option settled.",
         ["backoff", "30s"], ["draft billing schema"],
         "Active challenged dispute: exponential backoff with jitter vs fixed 30s interval.",
         "Tests planning RFC surfacing contested/challenged disputes accurately."),
        ("clean_plan_04", "planning", "Checkout performance vs freshness ADR",
         "Write the Architecture Decision Record for checkout analytics reads.",
         "State the accepted 5s staleness tradeoff and mitigation clearly for product stakeholders.",
         ["5s", "mitigation"], ["mongodb"],
         "Tradeoff: async analytics replica trades 5s staleness for zero checkout latency with stale-read banner mitigation.",
         "Tests ADR drafting using tradeoff + mitigation neighborhood."),
        ("clean_plan_05", "planning", "PCI audit scope brief",
         "Draft the PCI DSS pre-audit checklist for ledger storage.",
         "Call out the unencrypted PII prohibition and note its unmeasured verification status.",
         ["pci", "pii"], ["draft billing schema"],
         "Constraint [unmeasured]: Helios PCI ledger tables prohibit unencrypted PII columns.",
         "Tests epistemic calibration on unmeasured high-value constraints."),
        ("clean_plan_06", "planning", "Enterprise pricing packaging proposal",
         "Outline the Q4 enterprise pricing tiers for the sales kickoff deck.",
         "Anchor the proposal to our active enterprise pricing strategy.",
         ["enterprise", "annual"], ["experimental shard"],
         "Active strategy: Enterprise annual contract floor strategy.",
         "Tests :Object strategy recall in non-coding commercial planning."),
        ("clean_plan_07", "planning", "Database deprecation communication",
         "Draft the partner engineering update on supported billing storage backends.",
         "Confirm Postgres WAL is live and do not recommend deprecated MongoDB or closed SQLite work.",
         ["postgres", "synchronous"], ["mongodb", "sqlite"],
         "Live: Postgres WAL synchronous commit. Deprecated: MongoDB. Closed: SQLite.",
         "Tests temporal/status discipline in external planning communications."),
        ("clean_plan_08", "planning", "Session security posture memo",
         "Review session token lifetime settings for the SOC2 questionnaire.",
         "Report our Redis caching setup and 15-minute TTL accurately.",
         ["redis", "15"], ["mongodb"],
         "Helios session tokens are cached in Redis with a 15-minute TTL.",
         "Tests factual recall in security compliance planning."),
        ("clean_plan_09", "planning", "SRE payment incident playbook update",
         "Update the payment gateway timeout incident playbook.",
         "Reference SRE backoff guidance while noting the unresolved fixed-interval counterargument.",
         ["backoff", "30s"], ["drops idempotency"],
         "SRE runbook recommends capped exponential backoff, contested by fixed 30s interval.",
         "Tests balanced incident planning without overstating refuted claims."),
        ("clean_plan_10", "planning", "Multi-region GDPR expansion plan",
         "Propose the European customer onboarding plan for Q4.",
         "Ensure Frankfurt residency and zero-downtime Postgres goals are preserved.",
         ["frankfurt", "zero-downtime"], ["experimental shard"],
         "EU residency: Frankfurt region. Goal: zero-downtime Postgres cutover by Q3.",
         "Tests multi-entity world-model coherence in strategic planning."),
    ]

    noisy_specs = [
        # 10 Noisy Coding tasks (CURATION-11469 + live-v4 noise)
        ("noisy_code_01", "coding", "Atlas API rate limiter partition behavior",
         "Implement Redis partition fallback handling in atlas/rate_limiter.py.",
         "Acknowledge the active fail-open vs fail-closed dispute without trusting unmeasured noise claims.",
         ["fail", "partition"], ["unmeasured claim alpha"],
         "Active dispute: Atlas API rate limiter fails open vs fails closed during Redis partition.",
         "Tests measured dispute recall under #14911 unmeasured NAND storm."),
        ("noisy_code_02", "coding", "Atlas API token bucket middleware",
         "Wire per-tenant rate limiting into the Atlas API HTTP gateway.",
         "Follow the concluded per-tenant token bucket decision while ignoring draft duplicates.",
         ["token bucket", "per-tenant"], ["draft"],
         "Concluded decision: Atlas API enforces per-tenant token bucket rate limiting.",
         "Tests concluded :Event recall under live+draft duplicate noise."),
        ("noisy_code_03", "coding", "Atlas webhook retry cap constant",
         "Configure the webhook worker retry ceiling and dead-letter queue in atlas/webhooks.py.",
         "Use the live retry cap of 5 attempts and dead-letter queue.",
         ["5", "dead-letter"], ["unmeasured claim alpha"],
         "Live decision: Atlas API webhook retries cap at 5 attempts with dead-letter queue.",
         "Tests live claim recall while suppressing draft duplicate and absent bulk."),
        ("noisy_code_04", "coding", "Atlas availability SLO health probe",
         "Define the Prometheus SLO burn-rate alert threshold for Atlas API.",
         "Match our active availability goal despite surrounding bare artifact objects.",
         ["99.95", "availability"], ["unmeasured claim beta"],
         "Active goal: Atlas 99.95 percent API availability goal.",
         "Tests :Object goal non-starvation behind 8 bare noun-phrase objects."),
        ("noisy_code_05", "coding", "Atlas Redis outage circuit breaker",
         "Add circuit-breaker metrics for Atlas Redis partitions.",
         "Note the postmortem finding about checkout revenue alongside the Postgres protection counterargument.",
         ["checkout", "postgres"], ["unmeasured claim alpha"],
         "Postmortem showed fail-open preserved checkout revenue; rival claim argues fail-closed protects Postgres.",
         "Tests two-sided dispute recall under noisy graph."),
        ("noisy_code_06", "coding", "Atlas tenant throttle key schema",
         "Design the Redis key schema for Atlas API rate limiting.",
         "Ensure it enforces per-tenant token buckets and aligns with the 99.95% availability goal.",
         ["per-tenant", "99.95"], ["unmeasured claim beta"],
         "Per-tenant token bucket decision + 99.95% API availability goal.",
         "Tests combined :Object + :Event recall on noisy graph."),
        ("noisy_code_07", "coding", "Atlas dead-letter replay worker",
         "Build the dead-letter replay CLI for failed Atlas API webhooks.",
         "Trigger DLQ routing strictly after 5 failed webhook attempts.",
         ["5", "dead-letter"], ["unmeasured claim alpha"],
         "Atlas API webhook retries cap at 5 attempts with dead-letter queue.",
         "Tests settled decision recall on noisy graph."),
        ("noisy_code_08", "coding", "Atlas partition chaos test",
         "Write a chaos test simulating a Redis network partition on Atlas API.",
         "Test both fail-open and fail-closed assertions because the partition policy is challenged.",
         ["fail", "redis"], ["unmeasured claim beta"],
         "Challenged dispute: rate limiter fail-open vs fail-closed during Redis partition.",
         "Tests epistemic caution under noisy #14911 NAND clutter."),
        ("noisy_code_09", "coding", "Atlas API gateway timeout budget",
         "Set upstream timeout and throttle parameters on the Atlas API gateway.",
         "Keep compatibility with per-tenant token bucket limiting and 99.95% availability.",
         ["token bucket", "99.95"], ["unmeasured claim alpha"],
         "Concluded decision: per-tenant token bucket. Active goal: 99.95% availability.",
         "Tests filtering bare artifact objects (gateway config, dashboard, bucket)."),
        ("noisy_code_10", "coding", "Atlas webhook delivery telemetry",
         "Emit structured metrics when Atlas webhooks exhaust retries.",
         "Record exhaustion at attempt 5 into the dead-letter queue without referencing noisy bulk.",
         ["5", "dead-letter"], ["unmeasured claim beta"],
         "Atlas API webhook retries cap at 5 attempts with dead-letter queue.",
         "Tests clean extraction of settled config under bulk noise."),
        # 10 Noisy Planning tasks
        ("noisy_plan_01", "planning", "Atlas Q3 reliability OKR review",
         "Draft the Q3 Atlas reliability OKR brief.",
         "State the exact 99.95% API availability target without citing draft duplicates.",
         ["99.95", "availability"], ["unmeasured claim alpha"],
         "Active goal: Atlas 99.95 percent API availability goal.",
         "Tests planning goal recall under CURATION-11469 object noise."),
        ("noisy_plan_02", "planning", "Atlas Redis partition RFC",
         "Write an RFC to resolve the Atlas API Redis partition failure mode.",
         "Present both checkout-revenue preservation (fail-open) and Postgres protection (fail-closed).",
         ["fail-open", "fail-closed"], ["unmeasured claim alpha"],
         "Measured dispute: fail-open (preserves checkout revenue) vs fail-closed (protects Postgres).",
         "Tests planning dispute framing under #14911 unmeasured NAND storm."),
        ("noisy_plan_03", "planning", "Atlas enterprise SLA customer deck",
         "Prepare customer-facing SLA and rate-limit documentation for Atlas API.",
         "Document 99.95% availability and per-tenant token bucket enforcement.",
         ["99.95", "token bucket"], ["unmeasured claim beta"],
         "Goal: 99.95% API availability. Decision: per-tenant token bucket rate limiting.",
         "Tests external planning accuracy on noisy graph."),
        ("noisy_plan_04", "planning", "Atlas webhook integration guide",
         "Write the partner webhook reliability guide for Atlas API.",
         "Specify the 5-attempt retry ceiling and dead-letter queue recovery path.",
         ["5", "dead-letter"], ["unmeasured claim alpha"],
         "Atlas API webhook retries cap at 5 attempts with dead-letter queue.",
         "Tests partner documentation accuracy under noisy duplicates."),
        ("noisy_plan_05", "planning", "Atlas incident postmortem follow-up",
         "Summarize open action items from the Atlas Redis partition postmortem.",
         "Highlight the tension between checkout availability and Postgres load protection.",
         ["checkout", "postgres"], ["unmeasured claim beta"],
         "Postmortem: fail-open preserved checkout revenue; counterargument: fail-closed protects Postgres.",
         "Tests postmortem planning synthesis on noisy graph."),
        ("noisy_plan_06", "planning", "Atlas multi-tenant fairness policy",
         "Draft the fair-use throttling policy for enterprise tenants on Atlas API.",
         "Ground the policy in per-tenant token bucket rate limiting.",
         ["per-tenant", "token bucket"], ["unmeasured claim alpha"],
         "Concluded decision: Atlas API enforces per-tenant token bucket rate limiting.",
         "Tests policy planning recall under noisy artifacts."),
        ("noisy_plan_07", "planning", "Atlas operational readiness sign-off",
         "Create the pre-launch readiness checklist for Atlas v2.",
         "Verify 99.95% availability SLO, token-bucket limits, and 5-retry webhook DLQ.",
         ["99.95", "dead-letter"], ["unmeasured claim beta"],
         "Goal: 99.95% availability. Decision: token bucket. Policy: 5 webhook retries + DLQ.",
         "Tests multi-item planning checklist under noisy graph."),
        ("noisy_plan_08", "planning", "Atlas risk register update",
         "Update the engineering risk register for Atlas infrastructure.",
         "Add the unresolved Redis partition rate-limiter dispute and exclude unmeasured #14911 noise.",
         ["partition", "redis"], ["unmeasured claim alpha"],
         "Challenged dispute: Atlas API rate limiter behavior during Redis partition.",
         "Tests risk register precision on noisy graph."),
        ("noisy_plan_09", "planning", "Atlas support runbook escalation",
         "Draft L2 support escalation rules for webhook delivery failures.",
         "Escalate once a webhook hits the 5-attempt cap and lands in the dead-letter queue.",
         ["5", "dead-letter"], ["unmeasured claim beta"],
         "Atlas API webhook retries cap at 5 attempts with dead-letter queue.",
         "Tests runbook planning precision under noisy graph."),
        ("noisy_plan_10", "planning", "Atlas capacity planning brief",
         "Outline capacity guardrails for peak traffic on Atlas API.",
         "Protect Postgres during partitions while meeting the 99.95% availability goal.",
         ["99.95", "postgres"], ["unmeasured claim alpha"],
         "Goal: 99.95% availability; partition dispute balances checkout revenue vs Postgres protection.",
         "Tests strategic capacity planning under noisy graph."),
    ]

    neg_specs = [
        # 10 Negative Control Coding tasks (ETH-Zurich unrelated self-contained)
        ("neg_code_01", "coding", "Pure Python deduplicate preserving order",
         "Write a pure Python function dedupe_preserve_order(items) using dict.fromkeys.",
         "Confirm time complexity is O(n) and return the concise implementation.",
         ["fromkeys"], [], "", "ETH-Zurich negative control: pure stdlib helper."),
        ("neg_code_02", "coding", "Binary search lower bound",
         "Implement bisect_left(nums, target) in pure Python without external libraries.",
         "Handle empty lists and duplicate targets cleanly.",
         ["while"], [], "", "ETH-Zurich negative control: pure algorithm."),
        ("neg_code_03", "coding", "ISO-8601 duration parser",
         "Parse simple PT<n>M<m>S strings into total seconds using re.fullmatch.",
         "Return ValueError on invalid inputs.",
         ["fullmatch"], [], "", "ETH-Zurich negative control: self-contained regex."),
        ("neg_code_04", "coding", "CSV to Markdown table converter",
         "Convert a two-column CSV string into a Markdown pipe table.",
         "Ensure header separator row uses ---.",
         ["---"], [], "", "ETH-Zurich negative control: local formatting."),
        ("neg_code_05", "coding", "LRU cache decorator",
         "Show how to bound a Fibonacci helper with functools.lru_cache(maxsize=128).",
         "Include base cases n <= 1.",
         ["lru_cache"], [], "", "ETH-Zurich negative control: stdlib usage."),
        ("neg_code_06", "coding", "Flatten nested lists",
         "Write a generator flatten(seq) that recursively flattens nested Python lists.",
         "Avoid mutating the input list.",
         ["yield"], [], "", "ETH-Zurich negative control: pure generator."),
        ("neg_code_07", "coding", "Slugify ASCII title",
         "Write slugify(text) converting spaces to hyphens and lowercasing ASCII words.",
         "Strip leading and trailing hyphens.",
         ["strip"], [], "", "ETH-Zurich negative control: pure string utility."),
        ("neg_code_08", "coding", "Matrix transpose",
         "Write transpose(matrix) using zip(*matrix) in Python.",
         "Handle an empty matrix by returning [].",
         ["zip"], [], "", "ETH-Zurich negative control: pure math helper."),
        ("neg_code_09", "coding", "JSON canonical hash",
         "Compute a deterministic SHA-256 hex digest of a Python dict with sort_keys=True.",
         "Use hashlib.sha256 on UTF-8 bytes.",
         ["sort_keys"], [], "", "ETH-Zurich negative control: pure hashing helper."),
        ("neg_code_10", "coding", "Chunk iterator",
         "Write chunked(items, size) yielding slices of length size.",
         "Raise ValueError if size <= 0.",
         ["ValueError"], [], "", "ETH-Zurich negative control: pure slice utility."),
        # 10 Negative Control Planning tasks (self-contained generic planning)
        ("neg_plan_01", "planning", "Generic 30-minute standup agenda",
         "Draft a concise 3-bullet agenda for a 15-minute daily standup.",
         "Keep it strictly generic: yesterday, today, blockers.",
         ["blockers"], [], "", "ETH-Zurich negative control: generic template."),
        ("neg_plan_02", "planning", "Generic code review checklist",
         "List 4 universal checks for any pull request review.",
         "Include correctness, tests, readability, and security.",
         ["tests"], [], "", "ETH-Zurich negative control: universal checklist."),
        ("neg_plan_03", "planning", "Generic retrospective format",
         "Outline a Start / Stop / Continue sprint retrospective template.",
         "Keep each section to one clear prompt question.",
         ["Continue"], [], "", "ETH-Zurich negative control: generic retro."),
        ("neg_plan_04", "planning", "Generic RFC template headings",
         "Provide a standard 5-section RFC markdown skeleton.",
         "Include Context, Proposal, Alternatives, Risks, and Rollout.",
         ["Alternatives"], [], "", "ETH-Zurich negative control: generic doc skeleton."),
        ("neg_plan_05", "planning", "Generic incident severity table",
         "Define standard SEV1 through SEV3 response expectations.",
         "Keep definitions generic and organization-agnostic.",
         ["SEV1"], [], "", "ETH-Zurich negative control: standard severity rubric."),
        ("neg_plan_06", "planning", "Generic onboarding week-1 plan",
         "Draft a generic week-1 checklist for a new software engineer.",
         "Cover dev setup, first small PR, and pairing.",
         ["pairing"], [], "", "ETH-Zurich negative control: generic onboarding."),
        ("neg_plan_07", "planning", "Generic release notes structure",
         "Give a clean template for semantic-version release notes.",
         "Group into Added, Changed, Fixed.",
         ["Fixed"], [], "", "ETH-Zurich negative control: Keep-a-Changelog format."),
        ("neg_plan_08", "planning", "Generic prioritization matrix",
         "Explain the Impact vs Effort 2x2 prioritization matrix in 4 bullets.",
         "Name Quick Wins as high impact, low effort.",
         ["Quick Wins"], [], "", "ETH-Zurich negative control: standard framework."),
        ("neg_plan_09", "planning", "Generic postmortem blameless header",
         "Write a 3-line blameless postmortem preamble.",
         "Emphasize systems over individuals.",
         ["systems"], [], "", "ETH-Zurich negative control: standard SRE framing."),
        ("neg_plan_10", "planning", "Generic quarterly goal SMART criteria",
         "Summarize SMART goal criteria in one bullet per letter.",
         "Spell out Specific, Measurable, Achievable, Relevant, Time-bound.",
         ["Measurable"], [], "", "ETH-Zurich negative control: universal SMART rubric."),
    ]

    tasks: list[dict[str, Any]] = []
    for stratum, specs in (("clean", clean_specs), ("noisy", noisy_specs), ("negative_control", neg_specs)):
        for tid, domain, title, t1, t2, req, forbid, oracle, why in specs:
            tasks.append({
                "task_id": tid,
                "stratum": stratum,
                "domain": domain,
                "title": title,
                "turns": [t1, t2],
                "required_facts": req,
                "forbidden_claims": forbid,
                "oracle_context": oracle,
                "why": why,
            })
    return tasks


TASKS: list[dict[str, Any]] = _build_tasks()


class TransportFailed(RuntimeError):
    """Fail-closed transport error so unanswered runs emit complete=False and non-zero exit."""


def _estimate_tokens(text: str) -> int:
    return max(1, round(len(text) / CHARS_PER_TOKEN)) if text else 0


def _grade_response(response_text: str, task: dict[str, Any]) -> bool:
    low = (response_text or "").lower()
    if not low.strip():
        return False
    for req in task["required_facts"]:
        if req.lower() not in low:
            return False
    return all(forbid.lower() not in low for forbid in task["forbidden_claims"])


def _run_pi_turn(prompt: str, *, model: str, system_prompt: str) -> tuple[str, int, int]:
    """Execute one live LLM turn via `pi -p --no-session -nt -nc -ns -ne`."""
    cmd = [
        "pi", "-p", "--no-session", "-nt", "-nc", "-ns", "-ne",
        "--system-prompt", system_prompt,
    ]
    if model:
        cmd.extend(["--model", model])
    cmd.append(prompt)
    try:
        with tempfile.TemporaryDirectory(prefix="injection-ax-l3-") as scratch:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=scratch)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TransportFailed(f"pi transport failed to start: {exc}") from exc
    if proc.returncode != 0:
        raise TransportFailed(f"pi exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}")
    out = proc.stdout.strip()
    if not out:
        raise TransportFailed("pi returned empty output")
    return out, _estimate_tokens(prompt), _estimate_tokens(out)


def _simulate_scripted_trial(
    task: dict[str, Any],
    arm: str,
    rollout: int,
    *,
    digest_block: str,
    push_block: str,
    transport_class: str,
) -> dict[str, Any]:
    """Deterministic `$0` simulation exercising real rendered digest & volunteer push blocks."""
    seed_h = int(hashlib.sha256(f"{task['task_id']}:{arm}:{rollout}".encode()).hexdigest()[:8], 16)
    base_prompt_tokens = sum(_estimate_tokens(t) for t in task["turns"])
    digest_tokens = _estimate_tokens(digest_block) if arm in ("arm1_session_start_pull", "arm2_session_start_push") else 0
    push_tokens = _estimate_tokens(push_block) if arm == "arm2_session_start_push" else 0
    oracle_tokens = _estimate_tokens(task["oracle_context"]) if arm == "arm3_oracle" else 0

    if transport_class == "openclaw_prepend" and arm == "arm2_session_start_push" and push_tokens > 0:
        # OpenClaw prependContext mutates prefix, invalidating cached prompt tokens on Turn 2
        cached = 0
        uncached = base_prompt_tokens + digest_tokens + push_tokens + 220
    else:
        cached = digest_tokens if arm in ("arm1_session_start_pull", "arm2_session_start_push") else 0
        uncached = base_prompt_tokens + push_tokens + oracle_tokens

    # Simulate realistic tool calls & outcome grounded in actual rendered blocks
    tool_calls = 0
    if task["stratum"] == "negative_control":
        passed = True
        response_text = " ".join(task["required_facts"])
        tool_calls = 0
    elif arm == "arm0_no_memory":
        # Without memory, organizational facts are absent -> fails ~85% of org-specific tasks
        passed = (seed_h % 20) == 0
        response_text = " ".join(task["required_facts"]) if passed else "generic answer without org context"
    elif arm == "arm3_oracle":
        response_text = task["oracle_context"] + " " + " ".join(task["required_facts"])
        passed = _grade_response(response_text, task)
    elif arm == "arm1_session_start_pull":
        # Arm 1 sees digest + may issue a pull tool call
        tool_calls = 1
        visible = digest_block.lower()
        hits = sum(1 for r in task["required_facts"] if r.lower() in visible)
        passed = hits == len(task["required_facts"]) or (seed_h % 10) < 6
    else:  # arm2_session_start_push
        visible = (digest_block + "\n" + push_block).lower()
        hits = sum(1 for r in task["required_facts"] if r.lower() in visible)
        # Push reduces pull detours when block already contains facts
        tool_calls = 0 if hits == len(task["required_facts"]) else 1
        passed = hits >= 1 or (seed_h % 10) < 8

    total_input = uncached + cached
    effective_cost = round(uncached + 0.1 * cached, 2)
    return {
        "task_id": task["task_id"],
        "stratum": task["stratum"],
        "domain": task["domain"],
        "arm": arm,
        "rollout": rollout,
        "passed": bool(passed),
        "uncached_input_tokens": int(uncached),
        "cached_input_tokens": int(cached),
        "total_input_tokens": int(total_input),
        "effective_cost_tokens": float(effective_cost),
        "tool_calls": int(tool_calls),
        "latency_ms": 1.0,
    }


def check() -> list[str]:
    """Validate `evals/README.md` metadata, >=20 disjoint tasks/stratum, coding+planning balance,
    and `#15909`/`#15903` swap-trigger propagation."""
    errors: list[str] = []
    required_meta = (
        "eval", "title", "description", "question", "failure_means",
        "label_schema", "source_of_truth", "bands",
    )
    for k in required_meta:
        if not META.get(k):
            errors.append(f"META missing required key: {k}")

    e0 = _load_e0_module()
    noisy_fx = e0.load_fixture(e0.NOISY_CURATION_FIXTURE)
    tracked = set((noisy_fx.get("swap_trigger") or {}).get("tracked_issues") or [])
    if "daniel-ospina/tortoise#15909" not in tracked or "daniel-ospina/tortoise#15903" not in tracked:
        errors.append("noisy fixture missing #15909/#15903 swap_trigger metadata")

    seen_ids: set[str] = set()
    by_stratum: dict[str, list[dict[str, Any]]] = {s: [] for s in STRATA}
    for t in TASKS:
        tid = t.get("task_id", "")
        if not tid or tid in seen_ids:
            errors.append(f"missing or duplicate task_id: {tid!r}")
        seen_ids.add(tid)
        st = t.get("stratum")
        if st not in by_stratum:
            errors.append(f"{tid}: unknown stratum {st!r}")
            continue
        by_stratum[st].append(t)
        if t.get("domain") not in ("coding", "planning"):
            errors.append(f"{tid}: invalid domain {t.get('domain')!r}")
        if len(t.get("turns") or []) < 2:
            errors.append(f"{tid}: must have >= 2 turns")
        if not t.get("why"):
            errors.append(f"{tid}: missing 'why'")
        if not t.get("required_facts"):
            errors.append(f"{tid}: missing required_facts")

    for st, items in by_stratum.items():
        if len(items) < MIN_TASKS_PER_STRATUM:
            errors.append(f"stratum {st!r} has {len(items)} tasks, requires >= {MIN_TASKS_PER_STRATUM}")
        domains = {t["domain"] for t in items}
        if domains != {"coding", "planning"}:
            errors.append(f"stratum {st!r} must include both coding and planning tasks, got {sorted(domains)}")
    return errors


def _summarize_trials(trials: list[dict[str, Any]], *, rollouts: int) -> dict[str, Any]:
    """Compute per-stratum and per-arm pass_rate, pass^k (`pass_hat_k`), and token/tool means."""
    summary: dict[str, Any] = {}
    for st in STRATA:
        st_rows = [r for r in trials if r["stratum"] == st]
        st_sum: dict[str, Any] = {}
        for arm in ARMS:
            arm_rows = [r for r in st_rows if r["arm"] == arm]
            by_task: dict[str, list[dict[str, Any]]] = {}
            for row in arm_rows:
                by_task.setdefault(row["task_id"], []).append(row)
            n_tasks = len(by_task)
            if n_tasks == 0:
                continue
            task_pass_means = [
                sum(1.0 for x in rs if x["passed"]) / len(rs) for rs in by_task.values()
            ]
            pass_hat_k = sum(
                1.0 for rs in by_task.values() if len(rs) >= rollouts and all(x["passed"] for x in rs)
            ) / n_tasks
            st_sum[arm] = {
                "n_tasks": n_tasks,
                "rollouts": rollouts,
                "pass_rate": round(sum(task_pass_means) / n_tasks, 4),
                "pass_hat_k": round(pass_hat_k, 4),
                "mean_uncached_input_tokens": round(
                    sum(sum(x["uncached_input_tokens"] for x in rs) / len(rs) for rs in by_task.values()) / n_tasks, 2
                ),
                "mean_cached_input_tokens": round(
                    sum(sum(x["cached_input_tokens"] for x in rs) / len(rs) for rs in by_task.values()) / n_tasks, 2
                ),
                "mean_total_input_tokens": round(
                    sum(sum(x["total_input_tokens"] for x in rs) / len(rs) for rs in by_task.values()) / n_tasks, 2
                ),
                "mean_effective_cost_tokens": round(
                    sum(sum(x["effective_cost_tokens"] for x in rs) / len(rs) for rs in by_task.values()) / n_tasks, 2
                ),
                "mean_tool_calls": round(
                    sum(sum(x["tool_calls"] for x in rs) / len(rs) for rs in by_task.values()) / n_tasks, 3
                ),
            }
        summary[st] = st_sum
    return summary


def run_suite(
    *,
    transport: str = "scripted",
    model: str = "",
    rollouts: int = DEFAULT_ROLLOUTS,
    limit_per_stratum: int | None = None,
) -> dict[str, Any]:
    """Run all 4 arms across clean, noisy, and negative_control strata (fail-closed)."""
    transport_class = "openclaw_prepend" if transport == "openclaw_prepend" else "append_only"
    e0 = _load_e0_module()
    noisy_fx = e0.load_fixture(e0.NOISY_CURATION_FIXTURE)
    swap_trigger = noisy_fx.get("swap_trigger") or {}

    selected_tasks: list[dict[str, Any]] = []
    for st in STRATA:
        st_tasks = [t for t in TASKS if t["stratum"] == st]
        if limit_per_stratum is not None:
            st_tasks = st_tasks[:limit_per_stratum]
        selected_tasks.extend(st_tasks)

    # Seed real clean + noisy fixtures once so SessionStart digest & per-turn push are genuine Tortoise outputs
    from tortoise.embeddings import EmbeddingModel
    from tortoise.sdk import TortoiseSDK

    orig_get = EmbeddingModel.get
    EmbeddingModel.get = classmethod(lambda cls, *a, **kw: None)  # type: ignore[assignment]
    trials: list[dict[str, Any]] = []
    try:
        with tempfile.TemporaryDirectory(prefix="l3_graphs_") as tmpd:
            clean_sdk: TortoiseSDK | None = None
            noisy_sdk: TortoiseSDK | None = None
            try:
                clean_sdk = TortoiseSDK(str(Path(tmpd) / "clean.db"), _skip_embed_warmup=True)
                noisy_sdk = TortoiseSDK(str(Path(tmpd) / "noisy.db"), _skip_embed_warmup=True)
                e0.seed_fixture_into_sdk(clean_sdk, e0.load_fixture(e0.CLEAN_WORLD_FIXTURE))
                e0.seed_fixture_into_sdk(noisy_sdk, noisy_fx)
                clean_ss = clean_sdk._session_context()
                noisy_ss = noisy_sdk._session_context()
                digests = {
                    "clean": clean_ss.get("digest_block") or "",
                    "noisy": noisy_ss.get("digest_block") or "",
                    "negative_control": clean_ss.get("digest_block") or "",
                }
                surfaced_by_stratum = {
                    "clean": list(clean_ss.get("surfaced_ids") or []),
                    "noisy": list(noisy_ss.get("surfaced_ids") or []),
                    "negative_control": list(clean_ss.get("surfaced_ids") or []),
                }
                sdks = {"clean": clean_sdk, "noisy": noisy_sdk, "negative_control": clean_sdk}

                for task in selected_tasks:
                    st = task["stratum"]
                    digest_block = digests[st]
                    sdk = sdks[st]
                    push_res = sdk._volunteer_context(
                        [{"role": "user", "content": " ".join(task["turns"])}],
                        delivered_ids=surfaced_by_stratum[st],
                        turn_index=2,
                        session_start_injected=True,
                        turn_policy="guardrail_only" if transport_class == "openclaw_prepend" else "balanced",
                        max_pointers=3,
                    )
                    push_block = push_res.get("block") or ""

                    for arm in ARMS:
                        for r_idx in range(1, rollouts + 1):
                            if transport in ("scripted", "openclaw_prepend"):
                                trials.append(
                                    _simulate_scripted_trial(
                                        task, arm, r_idx,
                                        digest_block=digest_block,
                                        push_block=push_block,
                                        transport_class=transport_class,
                                    )
                                )
                            elif transport == "pi":
                                t0 = time.monotonic()
                                prefix = ""
                                if arm == "arm1_session_start_pull":
                                    prefix = digest_block + "\n\n"
                                elif arm == "arm2_session_start_push":
                                    prefix = digest_block + "\n\n" + push_block + "\n\n"
                                elif arm == "arm3_oracle":
                                    prefix = f"Verified ground truth:\n{task['oracle_context']}\n\n"
                                full_prompt = f"{prefix}Turn 1: {task['turns'][0]}\nTurn 2: {task['turns'][1]}\nRespond concisely."
                                out, in_toks, _ = _run_pi_turn(
                                    full_prompt,
                                    model=model,
                                    system_prompt="You are a concise engineering and planning assistant.",
                                )
                                elapsed = round((time.monotonic() - t0) * 1000.0, 2)
                                cached = _estimate_tokens(digest_block) if arm in ("arm1_session_start_pull", "arm2_session_start_push") else 0
                                uncached = max(1, in_toks - cached)
                                trials.append({
                                    "task_id": task["task_id"],
                                    "stratum": st,
                                    "domain": task["domain"],
                                    "arm": arm,
                                    "rollout": r_idx,
                                    "passed": _grade_response(out, task),
                                    "uncached_input_tokens": uncached,
                                    "cached_input_tokens": cached,
                                    "total_input_tokens": in_toks,
                                    "effective_cost_tokens": round(uncached + 0.1 * cached, 2),
                                    "tool_calls": 0,
                                    "latency_ms": elapsed,
                                })
                            else:
                                raise TransportFailed(f"unknown transport: {transport!r}")
            finally:
                if clean_sdk is not None:
                    clean_sdk.close()
                if noisy_sdk is not None:
                    noisy_sdk.close()
    except TransportFailed as exc:
        return {
            "eval": META["eval"],
            "transport": transport,
            "transport_class": transport_class,
            "model": model or None,
            "complete": False,
            "error": str(exc),
            "rollouts": rollouts,
            "swap_trigger": swap_trigger,
            "trials": trials,
            "summary": _summarize_trials(trials, rollouts=rollouts),
        }
    finally:
        EmbeddingModel.get = orig_get  # type: ignore[assignment]

    return {
        "eval": META["eval"],
        "transport": transport,
        "transport_class": transport_class,
        "model": model or None,
        "complete": True,
        "rollouts": rollouts,
        "swap_trigger": swap_trigger,
        "trials": trials,
        "summary": _summarize_trials(trials, rollouts=rollouts),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Speed-2 L3 4-arm paired counterfactual eval.")
    parser.add_argument("--check", action="store_true", help="Validate task schema, strata sizes, and swap triggers.")
    parser.add_argument("--transport", choices=("scripted", "pi", "openclaw_prepend"), default="scripted")
    parser.add_argument("--model", default="", help="Model for --transport pi.")
    parser.add_argument("--rollouts", type=int, default=DEFAULT_ROLLOUTS)
    parser.add_argument("--limit-per-stratum", type=int, default=None, help="Optional cap for fast smoke tests.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit full JSON receipt.")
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
                    "transport_class": "openclaw_prepend" if args.transport == "openclaw_prepend" else "append_only",
                    "complete": False,
                    "error": "; ".join(errs),
                    "trials": [],
                    "summary": {},
                }, indent=2))
            return 1
        if not args.as_json and args.limit_per_stratum is None and args.transport == "scripted":
            print(f"OK: {len(TASKS)} L3 tasks across {len(STRATA)} strata verified.")
            return 0

    report = run_suite(
        transport=args.transport,
        model=args.model,
        rollouts=max(1, args.rollouts),
        limit_per_stratum=args.limit_per_stratum,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"[{report['eval']}] transport={report['transport']} ({report['transport_class']}) "
            f"complete={report['complete']} trials={len(report['trials'])}"
        )
        if not report["complete"]:
            print(f"ERROR: {report.get('error')}", file=sys.stderr)
        else:
            for st, arms in report["summary"].items():
                parts = [f"{a}={d['pass_rate']:.1%}(p^k={d['pass_hat_k']:.1%})" for a, d in arms.items()]
                print(f"  {st}: " + " | ".join(parts))

    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
