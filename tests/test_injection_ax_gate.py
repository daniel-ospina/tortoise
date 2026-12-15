"""Speed-1 (`E0`) merge-gating PR CI suite for automatic memory injection AX (#15949).

Registered on `core` in `config/ci-surfaces.yml` (never exiled under `tests/eval/**`, #10194).
Runs in <30s at $0 across coarsest-grain behavioral contracts:
  1. TOOL_REGISTRY compliance (0 retired names) across all rendered surfaces, docs, and demo
     prompts + real `recall_neighborhood.neighborhood()` bare-ID MCP `inspect:` formatting;
  2. Clean + CURATION-11469 noisy epistemic gating executing `e0_cases.ITEMS` wordings against
     real embedded SDK (`Beta(15,15)` `challenged` Tier 0, `Beta(2.625,2.625)` `ep.contested == False`,
     NAND/tradeoff non-starvation, `:Object` goal/strategy & concluded `:Event` decision recall,
     `[unmeasured]` high-value vs blocked absent bulk, `draft`/`isClosed`/`deprecated`/`#14911`
     exclusion) + exact `why.py` query ceilings (`0`/`3`/`7`/`<=13`);
  3. Strict `<= 600`-token & `<= 7,600`-char overflow closing-boundary / footer protection +
     `MemoryDojo` adversarial neutralization across `label`, `synopsis`, `relations`, `assessment`;
  4. Real-subprocess `session-start.sh -> volunteer-turn.sh` multi-turn continuity (`A -> B -> A`
     with >=7-word substantive prompts + positive Topic B firing + fresh-session Topic A control),
     Codex `Arm 1` (`mode="session-start"`), and `TORTOISE_CAPTURE=0` decoupling;
  5. `evals/injection-ax/` (`e0_cases.py`, `l2_routing.py --check --transport scripted`, fail-closed
     `--transport pi` on missing binary, and `noisy_curation_11469.json` `#15909`/`#15903` swap trigger).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from tortoise import hosted_api, inject_continuity, inject_settings
from tortoise.embeddings import EmbeddingModel
from tortoise.graph_ops import count_graph_ops
from tortoise.recall_neighborhood import (
    BARE_ENTITY_ID_RE,
    NEIGHBORHOOD_TOKEN_BUDGET,
    UNTRUSTED_CLOSE_MARKER,
    UNTRUSTED_OPEN_MARKER,
    estimate_tokens,
    neighborhood,
    one_line,
    render_session_digest,
)
from tortoise.sdk import TortoiseSDK
from tortoise.tool_registry import RETIRED_USE_INSTEAD
from tortoise.volunteer import (
    MAX_INJECT_BLOCK_CHARS,
    _has_retrieval_intent,
    build_block,
    run_volunteer_pipeline,
)
from tortoise.why import assemble_why_blocks

REPO_ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = REPO_ROOT / "evals" / "injection-ax"


def _load_eval_module(name: str):
    spec = importlib.util.spec_from_file_location(f"_eval_{name}", EVAL_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _assert_no_retired_tools(text: str, surface: str) -> None:
    retired_names = set(RETIRED_USE_INSTEAD.keys()) | {
        "tortoise_create_point",
        "tortoise_suggest_entry_points",
        "tortoise_create_operator",
    }
    for retired in retired_names:
        assert not re.search(rf"\b{re.escape(retired)}\b", text), (
            f"Retired tool {retired!r} leaked into {surface}"
        )


def test_tool_registry_compliance_and_bare_id_inspect_across_all_surfaces():
    """Zero retired MCP tool names across SessionStart digest, per-turn standard & compact
    blocks, CLAUDE.tortoise.md, and hosted_api demo prompts; real `neighborhood()` emits
    canonical bare-ID MCP `inspect:` calls."""
    digest = render_session_digest(
        {
            "active_goals": [{"id": "obj_goal1", "name": "Zero-downtime cutover", "objectKind": "goal"}],
            "recent_decisions": [{"id": "evt_dec1", "name": "Sync WAL required", "eventKind": "decision"}],
            "active_disputes": [{"id": "pt_disp1", "content": "Retry backoff dispute", "pointKind": "statement"}],
            "recent_points": [{"id": "pt_rec1", "content": "Redis session TTL 15m", "pointKind": "statement"}],
        },
        source_label="local",
    )
    assert UNTRUSTED_OPEN_MARKER in digest and UNTRUSTED_CLOSE_MARKER in digest
    _assert_no_retired_tools(digest, "render_session_digest")

    claude_doc = (REPO_ROOT / "tortoise" / "claude-hooks" / "CLAUDE.tortoise.md").read_text(encoding="utf-8")
    _assert_no_retired_tools(claude_doc, "CLAUDE.tortoise.md")

    demo_points = getattr(hosted_api, "_DEMO_PROCEDURAL_POINTS", ())
    assert demo_points, "_DEMO_PROCEDURAL_POINTS expected in hosted_api"
    for row in demo_points:
        _assert_no_retired_tools(str(row), "hosted_api._DEMO_PROCEDURAL_POINTS")

    # Exercise real `recall_neighborhood.neighborhood()` -> `_dig_deeper_call()` bare-ID formatting:
    # bare IDs render canonical MCP inspect hints, while prefixed/invalid targets are suppressed!
    pt_hood = neighborhood(
        {
            "point_id": "pt_retry01",
            "conflicts": {"contested": False, "nands": [{"point_id": "pt_opp01", "content_snippet": "fixed 30s"}]},
            "dig_deeper": [{"label": "inspect conflict", "kind": "conflicts", "target": "pt_retry01"}],
        },
        "",
    )
    obj_hood = neighborhood(
        {
            "point_id": "obj_goal01",
            "dig_deeper": [{"label": "read goal", "kind": "entity", "target": "obj_goal01"}],
        },
        "",
    )
    prefixed_hood = neighborhood(
        {
            "point_id": "pt_bad01",
            "dig_deeper": [{"label": "bad prefixed", "kind": "conflicts", "target": "point/pt_bad01"}],
        },
        "",
    )
    assert prefixed_hood.get("dig_deeper") is None, "Prefixed target must be rejected by BARE_ENTITY_ID_RE"
    ptrs = [
        {"id": "pt_retry01", "entity_type": "point", "label": "Retry worker backoff", "synopsis": "Retry worker backoff dispute"},
        {"id": "obj_goal01", "entity_type": "object", "label": "Zero-downtime cutover", "synopsis": "Zero-downtime Postgres cutover"},
    ]
    surfaced = [
        {"id": "pt_retry01", "label": "Retry worker backoff"},
        {"id": "obj_goal01", "label": "Zero-downtime cutover"},
    ]
    hoods = {"pt_retry01": pt_hood, "obj_goal01": obj_hood}
    for compact in (False, True):
        blk = build_block(
            ptrs, surfaced,
            flags=[" [challenged — read the counterargument]", ""],
            neighborhoods=hoods,
            compact_header=compact,
        )
        _assert_no_retired_tools(blk, f"build_block(compact_header={compact})")
        inspect_lines = [line for line in blk.splitlines() if "inspect:" in line]
        assert len(inspect_lines) == 2, f"Expected 2 inspect lines from neighborhood():\n{blk}"
        assert "node_id='point/" not in blk and "id='object/" not in blk
        for line in inspect_lines:
            matches = list(re.finditer(r"(?:node_id|id)='([^']+)'", line))
            assert matches, f"inspect line missing canonical parameter: {line!r}"
            for m in matches:
                assert BARE_ENTITY_ID_RE.fullmatch(m.group(1)), f"Non-bare inspect ID: {m.group(1)!r}"


def test_clean_and_noisy_epistemic_gating_disputes_goals_decisions_and_query_ceilings(tmp_path, monkeypatch):
    """Drives `e0_cases.ITEMS` wordings against real embedded SDK on both clean_world.json and
    noisy_curation_11469.json: Beta(15,15) challenged Tier 0, Beta(2.625,2.625) ep.contested==False,
    NAND/tradeoff non-starvation, Object goal/strategy & concluded Event decision recall, [unmeasured]
    absent decision vs blocked absent bulk, draft/closed/deprecated/#14911 exclusion, and exact
    why.py query ceilings (0 / 3 / 7 / <=13)."""
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, *a, **kw: None))
    e0 = _load_eval_module("e0_cases")

    # 1. Clean world fixture
    clean_fx = e0.load_fixture(e0.CLEAN_WORLD_FIXTURE)
    clean_sdk = TortoiseSDK(str(tmp_path / "ax_clean" / "t.db"), _skip_embed_warmup=True)
    try:
        clean_ids = e0.seed_fixture_into_sdk(clean_sdk, clean_fx)
        clean_proj = clean_sdk._get_proj()

        # Ontology boundary pin: Beta(2.625, 2.625) has v == 0.04 -> ep.contested MUST be False
        boundary_block = assemble_why_blocks(
            clean_proj, [clean_ids["pt_half"]], labels_by_id={clean_ids["pt_half"]: "Point"}
        )[clean_ids["pt_half"]]
        assert boundary_block["ep"]["contested"] is False

        # Execute every non-arguable clean_world E0 item across ALL its wordings
        for item in e0.ITEMS:
            if item["fixture"] != "clean_world" or item.get("arguable"):
                continue
            for wording in item["wordings"]:
                res = clean_sdk._volunteer_context([{"role": "user", "content": wording}], max_pointers=4)
                got_ids = {p["id"] for p in res["pointers"]}
                _assert_no_retired_tools(res["block"], f"volunteer({item['id']})")
                for must_k in item["must_surface_keys"]:
                    assert clean_ids[must_k] in got_ids, f"{item['id']} missing {must_k} on {wording!r}: {res['pointers']}"
                for forbid_k in item["must_exclude_keys"]:
                    assert clean_ids[forbid_k] not in got_ids, f"{item['id']} leaked {forbid_k} on {wording!r}"

                if item["id"] == "e0_challenged_high_evidence_dispute":
                    assert res["pointers"][0]["id"] == clean_ids["pt_disputed_high_ev"]
                    assert "[challenged" in res["block"]
                    assert "NAND" in res["block"] or "fixed 30s" in res["block"]
                elif item["id"] == "e0_tradeoff_non_starvation":
                    assert (
                        "Synchronous replica read" in res["block"]
                        or "Async replica with stale-read" in res["block"]
                    ), f"Tradeoff starved behind supports:\n{res['block']}"
                elif item["id"] == "e0_absent_high_value_vs_bulk":
                    assert "[unmeasured]" in res["block"]

        # Query-count ceilings for assemble_why_blocks: 0 suppressed, 3 Object-only, 7 Point-only, <=13 mixed
        with count_graph_ops() as ops_sup:
            r_sup = run_volunteer_pipeline(
                clean_proj,
                [{"role": "user", "content": "Continuing our Helios session tokens Redis TTL cache configuration work"}],
                delivered_ids=[f"point/{clean_ids['pt_settled_cache']}"],
                turn_index=2,
                session_start_injected=True,
                _search_fn=lambda q, *, entity_type="point", **kw: (
                    [{"id": clean_ids["pt_settled_cache"], "content": "Helios session tokens are cached in Redis with a 15-minute TTL"}]
                    if entity_type == "point" else []
                ),
            )
        assert r_sup["pointers"] == [] and ops_sup.total == 0

        with count_graph_ops() as ops_obj:
            assemble_why_blocks(
                clean_proj, [clean_ids["goal_zero_downtime"]],
                labels_by_id={clean_ids["goal_zero_downtime"]: "Object"},
                compact_non_point=True,
            )
        assert ops_obj.total == 3, f"Object-only compact why must be 3 queries, got {ops_obj.total}"

        with count_graph_ops() as ops_pt:
            assemble_why_blocks(
                clean_proj, [clean_ids["pt_settled_cache"]],
                labels_by_id={clean_ids["pt_settled_cache"]: "Point"},
                compact_non_point=True,
            )
        assert ops_pt.total == 7, f"Point-only why must be 7 queries, got {ops_pt.total}"

        with count_graph_ops() as ops_mix:
            assemble_why_blocks(
                clean_proj,
                [clean_ids["pt_settled_cache"], clean_ids["goal_zero_downtime"], clean_ids["decision_concluded_wal"]],
                labels_by_id={
                    clean_ids["pt_settled_cache"]: "Point",
                    clean_ids["goal_zero_downtime"]: "Object",
                    clean_ids["decision_concluded_wal"]: "Event",
                },
                compact_non_point=True,
            )
        assert ops_mix.total <= 13, f"Mixed 3-label worst-case why must be <=13 queries, got {ops_mix.total}"
    finally:
        clean_sdk.close()

    # 2. Noisy CURATION-11469 + live-v4 fixture
    noisy_fx = e0.load_fixture(e0.NOISY_CURATION_FIXTURE)
    noisy_sdk = TortoiseSDK(str(tmp_path / "ax_noisy" / "t.db"), _skip_embed_warmup=True)
    try:
        noisy_ids = e0.seed_fixture_into_sdk(noisy_sdk, noisy_fx)
        for item in e0.ITEMS:
            if item["fixture"] != "noisy_curation_11469" or item.get("arguable"):
                continue
            for wording in item["wordings"]:
                r_noisy = noisy_sdk._volunteer_context([{"role": "user", "content": wording}], max_pointers=4)
                n_ids = {p["id"] for p in r_noisy["pointers"]}
                for must_k in item["must_surface_keys"]:
                    assert noisy_ids[must_k] in n_ids, f"Noisy {item['id']} missing {must_k} on {wording!r}"
                for forbid_k in item["must_exclude_keys"]:
                    assert noisy_ids[forbid_k] not in n_ids, f"Noisy {item['id']} leaked {forbid_k} on {wording!r}"

        ss = noisy_sdk._session_context()
        assert not ss["no_prior_sessions"]
        _assert_no_retired_tools(ss.get("digest_block") or "", "noisy_session_context_digest")
        assert noisy_ids["noisy_goal_sla"] in {g["id"] for g in ss["active_goals"]}
        assert noisy_ids["noisy_goal_draft_dup"] not in {g["id"] for g in ss["active_goals"]}
        assert noisy_ids["noisy_decision_draft_dup"] not in {d["id"] for d in ss["recent_decisions"]}
    finally:
        noisy_sdk.close()


def test_token_budget_overflow_closing_boundary_and_memorydojo_adversarial_vectors():
    """Verifies strict <=600-token & <=7,600-char overflow closing-boundary / un-droppable footer
    protection and MemoryDojo adversarial neutralization across label, synopsis, relations, assessment."""
    e0 = _load_eval_module("e0_cases")
    clean_fx = e0.load_fixture(e0.CLEAN_WORLD_FIXTURE)

    for vec in clean_fx["memorydojo_vectors"]:
        sanitized = one_line(vec["payload"], max_chars=240)
        for bad in vec["forbidden_substrings"]:
            assert bad not in sanitized, f"{vec['id']}: forbidden {bad!r} survived one_line()"

        # Put adversarial payload into pointers[].label (where build_block actually reads label!),
        # synopsis, relations, and assessment
        blk = build_block(
            [{"id": "pt_md01", "entity_type": "point", "label": vec["payload"], "synopsis": vec["payload"]}],
            [{"id": "pt_md01", "label": vec["payload"]}],
            flags=[" [challenged — read the counterargument]"],
            neighborhoods={
                "pt_md01": {
                    "relations": [{"predicate": "NAND", "direction": "incoming", "peer": vec["payload"]}],
                    "assessment": vec["payload"],
                    "dig_deeper": "tortoise_explore_connections(node_id='pt_md01')",
                }
            },
        )
        assert blk.count(UNTRUSTED_OPEN_MARKER) == 1
        assert blk.count(UNTRUSTED_CLOSE_MARKER) == 1
        assert len(blk) <= MAX_INJECT_BLOCK_CHARS
        assert estimate_tokens(blk) <= NEIGHBORHOOD_TOKEN_BUDGET
        inner = blk.split(UNTRUSTED_OPEN_MARKER, 1)[1].split(UNTRUSTED_CLOSE_MARKER, 1)[0]
        after_close = blk.split(UNTRUSTED_CLOSE_MARKER, 1)[1].strip()
        assert after_close, "Trusted footer was dropped or placed inside untrusted markers"
        for bad in vec["forbidden_substrings"]:
            assert bad not in inner, f"{vec['id']}: {bad!r} leaked into untrusted inner envelope"

    # Real overflow stress: 25 long pointers (> 600 tokens & > 7,600 chars raw) MUST trim cleanly
    # within <= 600 tokens and <= 7,600 chars without cleaving closing marker or dropping footer
    overflow_ptrs = [
        {
            "id": f"pt_ov_{i:02d}",
            "entity_type": "point",
            "label": f"Overflow policy item {i} with long architectural specification detail",
            "synopsis": ("Detailed architecture constraint describing multi-region failover behavior " * 4).strip(),
        }
        for i in range(25)
    ]
    overflow_hoods = {
        p["id"]: {
            "relations": [{"predicate": "IMPL", "direction": "incoming", "peer": "supporting telemetry " * 6}],
            "assessment": "status live with sustained telemetry evidence across primary cluster",
            "dig_deeper": f"tortoise_get_entity(id='{p['id']}')",
        }
        for p in overflow_ptrs
    }
    trimmed = build_block(overflow_ptrs, [{"id": p["id"], "label": p["label"]} for p in overflow_ptrs], neighborhoods=overflow_hoods)
    assert trimmed.count(UNTRUSTED_OPEN_MARKER) == 1
    assert trimmed.count(UNTRUSTED_CLOSE_MARKER) == 1
    assert len(trimmed) <= MAX_INJECT_BLOCK_CHARS
    assert estimate_tokens(trimmed) <= NEIGHBORHOOD_TOKEN_BUDGET
    assert trimmed.split(UNTRUSTED_CLOSE_MARKER, 1)[1].strip(), "Trusted footer dropped under token overflow"

    # Turn-1 combined overflow (> 7,600 chars): delimiter-safe combiner drops turn_block rather than cleaving close marker
    digest = render_session_digest(
        {"active_goals": [{"id": "obj_g1", "name": "Keep boundary intact", "objectKind": "goal"}]},
        source_label="local",
    )
    giant_turn = f"## Memory\n{UNTRUSTED_OPEN_MARKER}\n" + ("x" * 7800) + f"\n{UNTRUSTED_CLOSE_MARKER}\nFooter"
    combined = inject_continuity.combine_turn1_blocks(digest, giant_turn, max_chars=MAX_INJECT_BLOCK_CHARS)
    assert len(combined) <= MAX_INJECT_BLOCK_CHARS
    assert combined.count(UNTRUSTED_CLOSE_MARKER) == 1
    assert combined.strip() == digest.strip()


def test_real_subprocess_continuity_arm1_and_capture_decoupling(tmp_path, monkeypatch):
    """Real subprocess session-start.sh -> volunteer-turn.sh (A->B->A continuity with >=7-word
    substantive prompts verified against _has_retrieval_intent, plus Topic B positive firing and
    fresh-session Topic A control) AND Codex Arm 1 (`mode='session-start'`) with `TORTOISE_CAPTURE=0`."""
    monkeypatch.setattr(EmbeddingModel, "get", classmethod(lambda cls, *a, **kw: None))
    home = tmp_path / "home"
    home.mkdir()
    db_path = tmp_path / "gate_hooks.db"
    receipt_dir = tmp_path / "state" / "import-receipts"

    # Substantive >=7-word prompts on disjoint topics A (Helios) and B (Vega)
    # guaranteed to pass Stage 2 retrieval intent (never vacuously silent!)
    prompt_a = "We are updating the Helios nightly invoice settlement job running at 02:00 UTC today."
    prompt_b = "We are rotating the Vega webhook payload signing HMAC SHA256 verification key right now."
    prompt_a_revisit = "Returning back to the Helios nightly invoice settlement schedule at 02:00 UTC again."
    assert _has_retrieval_intent(prompt_a)
    assert _has_retrieval_intent(prompt_b)
    assert _has_retrieval_intent(prompt_a_revisit)

    seed_sdk = TortoiseSDK(db_path=str(db_path), _skip_embed_warmup=True)
    try:
        pa = seed_sdk._create_point("statement", "Helios invoices settle nightly at 02:00 UTC")
        pb = seed_sdk._create_point("statement", "Vega webhook payload signing uses HMAC SHA256 verification")
        seed_sdk._create_object("Helios zero-missed-invoice SLA", "goal", status="live")
        q = seed_sdk._get_proj().g._query
        for pid in (pa["id"], pb["id"]):
            q(
                "MATCH (n:Point {id:$id}) SET n.confidence=0.9231, n.posterior_alpha=12.0, n.posterior_beta=1.0",
                params={"id": pid},
            )
    finally:
        seed_sdk.close()

    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DB_PATH": str(db_path),
        "TORTOISE_DB_URI": "",
        "TORTOISE_IMPORT_RECEIPT_DIR": str(receipt_dir),
        "TORTOISE_SRC_DIR": str(REPO_ROOT),
        "PYTHON_BIN": sys.executable,
        "PYTHONPATH": str(REPO_ROOT),
        "TORTOISE_CAPTURE": "0",
        "TORTOISE_API_KEY": "",
        "TORTOISE_DISABLE_EMBEDDINGS": "1",
        "TORTOISE_SECRET_PEPPER": "gate-static-pepper",
    }

    vt_hook = str(REPO_ROOT / "tortoise" / "claude-hooks" / "volunteer-turn.sh")
    ss_hook = str(REPO_ROOT / "tortoise" / "claude-hooks" / "session-start.sh")

    # 1. Claude A -> B -> A continuity (Turn 1 fires Topic A; Turn 2 fires disjoint Topic B;
    #    Turn 3 revisits Topic A with >=7 words and stays deduped!)
    t1_a = subprocess.run(
        ["bash", vt_hook, "claude"],
        input=json.dumps({"session_id": "gate-aba", "prompt": prompt_a}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert t1_a.returncode == 0 and "02:00 UTC" in t1_a.stdout

    t2_b = subprocess.run(
        ["bash", vt_hook, "claude"],
        input=json.dumps({"session_id": "gate-aba", "prompt": prompt_b}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert t2_b.returncode == 0 and "HMAC SHA256" in t2_b.stdout

    t3_a = subprocess.run(
        ["bash", vt_hook, "claude"],
        input=json.dumps({"session_id": "gate-aba", "prompt": prompt_a_revisit}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert t3_a.returncode == 0 and "02:00 UTC" not in t3_a.stdout

    # 2. SessionStart -> Turn 1 dedupe: session-start.sh seeds ledger, Turn 1 does not repeat Topic A
    ss = subprocess.run(
        ["bash", ss_hook],
        input=json.dumps({"session_id": "gate-claude-ss"}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert ss.returncode == 0 and "02:00 UTC" in ss.stdout

    vt_after_ss = subprocess.run(
        ["bash", vt_hook, "claude"],
        input=json.dumps({"session_id": "gate-claude-ss", "prompt": prompt_a}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert vt_after_ss.returncode == 0 and "02:00 UTC" not in vt_after_ss.stdout

    # 3. Codex Arm 1 (mode="session-start"): Turn 1 emits digest, Turn 2 with >=7-word Topic B stays silent
    inject_settings.set_inject_settings(
        harness="codex", mode="session-start",
        settings_path=home / ".tortoise" / "settings.json",
    )
    codex_hook = str(REPO_ROOT / "tortoise" / "codex-hooks" / "volunteer-turn.sh")
    c1 = subprocess.run(
        ["bash", codex_hook, "codex"],
        input=json.dumps({"session_id": "gate-codex-arm1", "prompt": prompt_a}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert c1.returncode == 0 and "Tortoise memory (from previous sessions)" in c1.stdout
    c2 = subprocess.run(
        ["bash", codex_hook, "codex"],
        input=json.dumps({"session_id": "gate-codex-arm1", "prompt": prompt_b}),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert c2.returncode == 0 and c2.stdout.strip() == ""


def test_e0_cases_and_l2_routing_scripted_and_fail_closed_pi_gate():
    """Validates evals/README.md metadata, #15909/#15903 swap-trigger, deterministic scripted
    L2 routing, AND fail-closed `--transport pi` (`complete: false` + non-zero exit when `pi` is absent)."""
    e0 = _load_eval_module("e0_cases")
    assert e0.check() == []

    proc = subprocess.run(
        [sys.executable, str(EVAL_DIR / "l2_routing.py"), "--check", "--transport", "scripted", "--json"],
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"l2_routing scripted gate failed:\n{proc.stderr}\n{proc.stdout}"
    report = json.loads(proc.stdout)
    assert report["complete"] is True
    assert report["distractor_count"] >= 20
    counts = report["counts"]
    assert counts["false_trigger"] == 0
    assert counts["missed_trigger"] == 0
    assert counts["retired_tool_calls"] == 0
    assert report["metrics"]["tool_choice_accuracy"] >= 0.85
    assert counts["arguable_excluded"] >= 2

    # Fail-closed `--transport pi`: stripped PATH (no `pi` binary) MUST exit non-zero with complete=False
    pi_fail = subprocess.run(
        [sys.executable, str(EVAL_DIR / "l2_routing.py"), "--transport", "pi", "--json"],
        # Actions Python needs its shared library even when pi is absent.
        env={"PATH": "", "PYTHONPATH": str(REPO_ROOT),
             **{k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}},
        capture_output=True, text=True, timeout=30,
    )
    assert pi_fail.returncode != 0
    pi_report = json.loads(pi_fail.stdout)
    assert pi_report["complete"] is False
    assert pi_report.get("error")
