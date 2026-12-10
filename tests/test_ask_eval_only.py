"""#3849 — the ask lane is EVAL-ONLY: surface-removal contract (N1-N7).

Owner-directed surface curation (plan objectives 5 and 9): ``ask`` is not an
intended product surface. It must not appear in the MCP surface (registry →
``tools/list`` / ``tools/call``), in the SDK, or on either REST surface; it
survives as the eval-only home ``tortoise/ask_lane.py``.

Every assertion below EXECUTES real code — a registry read, a real FastMCP
registration, a real mounted-HTTP ``tools/list``, a real app route table, a
real lane invocation. None of them greps a source file to prove removal (the
source-text variant is exactly what the old R14 guard did, and it can be
satisfied by a comment).

⛔ The literal MCP tool name cannot appear in this tree (#3849 §8 makes its
absence a ``git grep`` gate), so the name is COMPOSED as ``_ASK_TOOL`` below.
The assertions are about the name's absence; spelling it out would defeat the
gate they verify.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.sdk import TortoiseSDK

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Composed, never literal — see the module docstring.
_ASK_TOOL = "tortoise" + "_ask"
_ASK_ROUTE = "/v1/" + "ask"
# The removed exposure-gate env var + function: named only via composition,
# because #3849 §8 makes their literal absence a `git grep` gate. N5 must
# still SET the flag and probe for the function to prove the gate is gone —
# which is exactly why the names are composed here.
_EXPOSURE_FLAG = "TORTOISE_ENABLE" + "_ASK"
_EXPOSURE_FN = "ask_exposure" + "_enabled"

_CANONICAL_13 = {
    "answer", "abstained", "question_type", "question_date", "evidence",
    "context_tokens", "model", "provider", "route", "cost_estimate_usd",
    "duration_ms", "retrieval_degraded", "retrieved_session_ids",
}


@pytest.fixture(autouse=True)
def _local_graph_lane(monkeypatch):
    """The ambient shell may carry ``TORTOISE_API_URL`` (fleet env); the
    eval lane is a LOCAL-graph lane and refuses when it is set. Isolation,
    not a skip — the lane call below really executes.

    The process-global ask-reader cache is ALSO reset around every test
    (the sibling lane suites — test_ask_sdk / test_d3_session_identity /
    test_w4_why_enrichment — do the same): ``run_ask_lane`` caches its
    reader under a namespace key, and a leaked entry makes a later
    ``monkeypatch.setattr(al, "_default_ask_reader_factory", ...)`` a
    no-op — an order-dependent FALSE PASS rather than a failure."""
    from tortoise.ask_lane import _reset_ask_reader_cache_for_tests

    monkeypatch.delenv("TORTOISE_API_URL", raising=False)
    _reset_ask_reader_cache_for_tests()
    yield
    _reset_ask_reader_cache_for_tests()


class _CapturingReader:
    """Reader stub capturing the system + user prompts actually sent."""

    model = "stub-reader"
    provider = "stub"
    route = "stub"
    last_route = "stub"
    last_finish_reason = "stop"
    last_completion_tokens = 3

    def __init__(self, reply: str = "stub answer") -> None:
        self.reply = reply
        self.calls = 0
        self.last_system: str | None = None
        self.last_user: str | None = None

    def complete(self, *, system: str, user: str) -> str:
        self.calls += 1
        self.last_system = system
        self.last_user = user
        return self.reply

    def close(self) -> None:
        pass


def _seed(sdk: TortoiseSDK) -> None:
    from tests.test_ask_sdk import _seed_event_graph
    _seed_event_graph(sdk, [
        {"content": "the gym schedule is Monday and Wednesday",
         "eventId": "ev1", "session_date": "2026-08-01", "speaker": "user"},
    ])


# ── N1: no public ask surface; the eval-only entry still executes ──────────

def test_n1_sdk_exposes_no_ask_entry_point():
    """RED mutation: re-add ``def ask(...)`` to ``TortoiseSDK`` (a half-done
    rename) → the ``hasattr`` assertions fail."""
    import tortoise.sdk as sdk_mod

    assert not hasattr(TortoiseSDK, "ask"), \
        "TortoiseSDK.ask must not resolve (#3849: removed from the SDK)"
    assert not hasattr(TortoiseSDK, "ask_assembled"), \
        "TortoiseSDK.ask_assembled must not resolve (#3849)"
    assert not hasattr(TortoiseSDK, "_post_ask"), \
        "the hosted ask client was removed with the REST surface (#3849)"
    # No dead module-level exports either: removal means it does not resolve.
    assert not hasattr(sdk_mod, "ASK_SDK_TIMEOUT_S")
    assert not hasattr(sdk_mod, "_ask_reader_cache")
    assert not hasattr(sdk_mod, "_LockedReader")
    # Anti-over-removal: the hit annotator is KEPT (assembly.py uses it).
    assert hasattr(TortoiseSDK, "_annotate_ask_hits")


def test_n1_eval_lane_entry_is_callable_and_returns_the_13_field_shape(monkeypatch):
    """RED mutation: delete/rename ``run_ask_lane`` in ask_lane.py → ImportError
    / AttributeError here (the eval lane must SURVIVE the surface removal)."""
    import tortoise.ask_lane as al
    from tests.test_ask_sdk import _install_fake, _new_sdk

    assert callable(al.run_ask_lane)
    assert callable(al.run_ask_assembled)
    sdk = _new_sdk()
    try:
        _seed(sdk)
        _install_fake(sdk, monkeypatch)
        result = al.run_ask_lane(sdk, "what is the gym schedule?",
                                 question_date="2026-08-29")
        assert set(result) == _CANONICAL_13
        assert result["answer"]
    finally:
        sdk.close()


# ── N2: the MCP surface registers and lists no ask tool ───────────────────

def test_n2_registry_registration_has_no_ask_tool():
    """RED mutation: restore the ask ToolDefinition in ``TOOL_REGISTRY`` →
    ``register_all`` registers it → the absence assertion fails."""
    from fastmcp import FastMCP

    from tortoise.tool_registry import TOOL_REGISTRY, FastMCPAdapter

    mcp = FastMCP("t3849")
    FastMCPAdapter(mcp).register_all(
        TOOL_REGISTRY, {t.name: (lambda: None) for t in TOOL_REGISTRY})
    registered = {getattr(c, "name", None)
                  for c in mcp._local_provider._components.values()}
    assert len(registered) == len(TOOL_REGISTRY), \
        "the probe must register EVERY registry entry (else absence is vacuous)"
    assert _ASK_TOOL not in registered


def test_n2_mcp_tools_list_serves_no_ask_tool(monkeypatch):
    """The MCP PROTOCOL listing (real mounted HTTP app) serves no ask tool.

    RED mutation: restoring the registry entry ALONE is not enough — the
    module-bottom ``register_all`` skips an entry with no handler, so
    ``tools/list`` only regains it when the ``mcp_server`` handler is
    restored too (N2's direct ``register_all`` assertion catches the
    registry-only restore)."""
    from tests.test_mcp_server_auth_modes import _mcp_post, _mounted_test_client
    from tortoise.mcp_server import create_http_app
    from tortoise.tool_registry import get_http_allowed

    app = create_http_app(allowed_origins=["http://localhost:8000"],
                          auth_mode="none")
    with _mounted_test_client(app) as tc:
        r = _mcp_post(tc, {"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                           "params": {}})
        data_line = next((ln[6:] for ln in r.text.splitlines()
                          if ln.startswith("data: ")), r.text)
        names = [t["name"] for t in
                 json.loads(data_line).get("result", {}).get("tools", [])]
    # The floor guards against SILENT shrinkage, so it moves only with a recorded
    # reason: #3540 consolidated two per-source switches (github_index,
    # session_recording) into `tortoise_manage_sources`, which is a net -1 on
    # the LISTED surface (2 retired, 1 added) — 75 listed before, 74 then.
    # TWO recorded moves land on this floor together, and 66 is the only figure both
    # imply:
    #   #4282 (this change) — `graph_overview` absorbs four LISTED names
    #   (`tortoise_overview`, `tortoise_audit`, `tortoise_validate_domain`,
    #   `tortoise_summarize_structure`) and adds itself, a net -3. The fifth absorbed
    #   member, `tortoise_dream_health`, is declared `http_policy=False` (stdio-only),
    #   so it was NEVER in this listing and contributes nothing here — counting it
    #   would under-read the floor by one.
    #   #4282 Phase 3.2 (main) — the five `run_onboarding` tools the owner ruled OFF the MCP
    #   (`docs/product/canonical-mcp-tools.md`, settled 2026-09-22, amendment (b) waiving the
    #   replacement warning) were all `http_policy=True`, so every one was in this listing:
    #   74 - 5 = 69 measured there, and 69 - 3 = 66 here.
    #   #11609 batch 1 — four no-destination tools were ARCHIVED (`tortoise_analyze`,
    #   `tortoise_backfill_v25`, `tortoise_packs_list`, `tortoise_pack_install`). THREE
    #   of them were in this listing (the fourth, `tortoise_backfill_v25`, was
    #   `http_policy=False`), so 66 - 3 = 63 measured here. Lowered to 63 with that
    #   measurement, not to whatever a green run last produced.
    #   #11609 Phase 2 (this branch) — nine READ/QUERY doors retired into five
    #   containers. ALL NINE were `http_policy=True` and ALL FIVE containers are too,
    #   so the listing moves by -9 + 5 = -4: 63 - 4 = 59, re-measured from the
    #   registry's own `http_policy` population (64 live entries, 59 advertised; the
    #   five stdio-only rows include `tortoise_mine_conversations`).
    #   #11609 batch 2 (the WRITE/MUTATE containers) — fourteen doors retired into six
    #   containers. The move is NOT `http_policy`-neutral at either end, and the
    #   arithmetic must say so: `tortoise_dream` is the one absorbed door with
    #   `http_policy=False` (so 13 of the 14 were in this listing) and
    #   `tortoise_refresh_confidence` is the one container that is stdio-only (so 5
    #   of the 6 join it): 59 - 13 + 5 = 51 measured here (56 live entries, 51
    #   advertised, the five stdio-only rows being `expand_relationships`,
    #   `index_files`, `mine_conversations`, `org_create`, `refresh_confidence`).
    #   The two waves are disjoint at both ends, so their adjustments compose; stating
    #   either one's net as if both sides were wholly `http_policy=True` would have
    #   hidden a real exemption behind a coincidence (the sibling derivation in
    #   `test_10084_graph_argument_omit_first` records the same split).
    #   #11609 lane C (SOURCES/MINE/SESSION, this PR) — the listing is EXACTLY the
    #   ADVERTISED population minus its `http_policy=False` rows, so it moves with the
    #   live surface and nothing else: this lane's six containers retire SEVEN advertised
    #   doors and add six live names (67 - 7 + 6 = 66 at its own head; composed with
    #   lane B, which retired fourteen and added six, 60 - 1 = 59). The exclusion set is
    #   unchanged at FIVE (`tortoise_expand_relationships`, `tortoise_index_sources_from_directory`,
    #   `tortoise_mine_knowledge_from_directory`, `tortoise_org_create`,
    #   `tortoise_refresh_confidence` — measured, `set(TOOL_REGISTRY) - set(get_http_allowed())`),
    #   so the floor moves 55 = 60 - 5 -> 54 = 59 - 5, the same -1 the live surface moves.
    #   #11609 Phase 2 READ/QUERY (this PR, MERGED) — nine READ doors retire into five
    #   containers (the sixth, `tortoise_graph_overview`, was already live via #10914).
    #   ALL NINE doors were `http_policy=True` and ALL FIVE arriving containers are too,
    #   so the listing moves by -9 + 5 = -4: 54 - 4 = **50**, re-measured from the
    #   registry's own `http_policy` population (55 live entries, 50 advertised). The
    #   exclusion set is still FIVE and unchanged by this wave, so the floor moves
    #   exactly with the live surface: 50 = 50 live `http_policy` entries - 5.
    #   #11609 DOOR RETIREMENT (lane E) — SEVEN advertised doors retire FORWARD and
    #   NO container row arrives, so the listing moves by exactly -7: 50 - 7 = **43**,
    #   re-measured from the registry's own `http_policy` population (48 live entries, 43
    #   advertised). ALL SEVEN were `http_policy=True` and the exclusion set is still the
    #   same FIVE, so the floor moves with the live surface and nothing else: 43 = 48 - 5.
    #   #11609 lane P1 — the two POINT-shaped doors retire FORWARD and NO
    #   container row arrives (`create_entity`'s `type="point"`/`type="diary"` ARMS are
    #   built on a tool already in this population), so the listing moves by exactly -2:
    #   43 - 2 = **41**, re-measured from the registry's own `http_policy` population
    #   (46 live entries, 41 advertised). Both doors were `http_policy=True`, and the
    #   exclusion set is unchanged, so the floor moves with the live surface and nothing
    #   else: 41 = 46 - 5.
    #   #11609 P2's CONFIDENCE ARMS — TWO more advertised doors retire FORWARD and NO
    #   container row arrives: 41 - 2 = **39**, re-measured (44 live entries, 39
    #   advertised). Both were `http_policy=True` and the exclusion set is still the same
    #   FIVE, so again the floor moves with the live surface only: 39 = 44 - 5.
    #   #11609 lane P6 — FOUR more advertised doors retire FORWARD in two units, NO
    #   container row arriving in either: the `rest_spec` pair (`issue_insight`,
    #   `session_context` → `search_knowledge(mode="issue_insight")` /
    #   `check_confidence(session=True)`) and the DELETE pair (`delete_point`,
    #   `delete_entity` → the kept `tortoise_delete` entry). So 39 - 2 - 2 = **35**,
    #   re-measured from the registry's own `http_policy` population (40 live entries, 35
    #   advertised). All four were `http_policy=True` and the exclusion set is still the
    #   same FIVE, so again the floor moves with the live surface only: 35 = 40 - 5.
    #   ⛔ #11609 lane P7 moves it once more, and the exclusion set does NOT move with it:
    #   FIVE advertised `http_policy=True` doors retire forward (`create_edge`,
    #   `create_operator`, `events_poll`, `delete`, `list_graphs`) and FOUR
    #   `http_policy=True` targets register (`poll_events`, `delete_knowledge`,
    #   `get_historical_knowledge`, `link_entities`), so 35 - 5 + 4 = **34**,
    #   re-measured from the registry (39 live entries, 34 advertised) — the same move
    #   `test_10084_graph_argument_omit_first` already records for the advertising view.
    #   The five `http_policy=False` rows are unchanged, so 34 = 39 - 5.
    #   ⛔ #11609 lane P11 (the nine envelope doors) retires NINE doors and registers
    #   NOTHING. EIGHT were `http_policy=True` and every one of the eight delivered into a
    #   container ALREADY in this view (`search_knowledge`, `list_knowledge`,
    #   `check_confidence`, `graph_overview`), so no container row arrives and the listing
    #   moves by exactly -8: 34 - 8 = **26**, re-measured from the registry's own
    #   `http_policy` population (30 live entries, 26 advertised). The NINTH door,
    #   `expand_relationships`, was `http_policy=False`, so it was never in this view —
    #   but it WAS one of the five exclusion rows, so the exclusion term moves 5 -> 4
    #   (the remaining four are still `http_policy=False`), which is why this view moves
    #   by the eight departures and not by the nine: 26 = 30 - 4. That ninth door moved
    #   the UNFILTERED census instead, and `test_10084_graph_argument_omit_first` derives
    #   that move separately — the two numbers are not interchangeable.
    #   ⛔ #11609 lane P12 (the last three doors) archives TWO and registers NOTHING, and
    #   the two are NOT the same kind of row — which is why this view moves by one, not
    #   two. `tortoise_query` was `http_policy=True`, so its departure is a straight -1
    #   (26 -> 25). `tortoise_org_create` was `http_policy=False` — it answered stdio only
    #   and its handler returns the -32004 HTTP-exclusion refusal — so it was one of the
    #   exclusion rows, not an advertised one: it moves the exclusion term 4 -> 3 and the
    #   advertised listing not at all. Re-measured from the registry at this head
    #   (`TOOL_REGISTRY` 28 live entries, `_get_http_allowed()` 25 advertised, 3 excluded:
    #   `index_sources_from_directory`, `mine_knowledge_from_directory`,
    #   `refresh_confidence`), so **25 = 28 - 3**. The third door P12 left standing
    #   (`tortoise_ingest`) is in both populations and does not move this number.
    #   ⛔ #14919 archived that third door, and it WAS `http_policy=True` — so unlike
    #   `tortoise_org_create` this is a straight -1 on the advertised listing, not a
    #   move in the exclusion term: 25 -> **24 = 27 - 3**, with the same three
    #   exclusions. Re-measured from the registry at this head (`TOOL_REGISTRY` 27 live
    #   entries, `_get_http_allowed()` 24 advertised).
    #   The two later doors both carry `http_policy=True` (#15540's `tortoise_choices` and
    #   #15147 S9's `tortoise_rank_options`), so `TOOL_REGISTRY` 29 live entries,
    #   `_get_http_allowed()` **26** advertised, the same three exclusions: 26 = 29 - 3.
    # Anything BELOW 24 is unexplained shrinkage and this arm reds on it; lowering the
    # floor again needs the same kind of recorded reason, never a green run.

    assert len(names) >= 24, f"default surface shrank to {len(names)}"
    # The floor is a proxy for the real invariant, and a proxy cannot tell a
    # recorded consolidation from a silent drop. Pin the invariant itself: the
    # default HTTP listing serves EXACTLY the registry's `http_policy` population
    # — the same `get_http_allowed()` the `_HTTPToolFilter` reads (#454) — so a
    # name the listing drops while the registry still allows it reds here, and so
    # does an http-excluded tool leaking onto the tenant surface. The floor stays
    # as the separate signal that the POPULATION shrank (both sides shrink
    # together when an entry leaves the registry), which this equality cannot see.
    assert set(names) == set(get_http_allowed()), (
        "the default HTTP listing must be exactly the registry's http_policy "
        f"population; listed-but-not-allowed={sorted(set(names) - set(get_http_allowed()))}, "
        f"allowed-but-unlisted={sorted(set(get_http_allowed()) - set(names))}")
    assert _ASK_TOOL not in names


# ── N3: no ask curation group ─────────────────────────────────────────────

def test_n3_group_catalogue_has_no_ask_group():
    """RED mutation: re-add the ``"ask"`` group entry to ``GROUP_BY_NAME`` →
    ``tool_groups()`` gains the key and ``tools_by_group("ask")`` is non-empty."""
    from tortoise.tool_registry import tool_groups, tools_by_group

    assert "ask" not in tool_groups(), "the ask curation group was removed (#3849)"
    assert tools_by_group("ask") == []


# ── N4/N5: no REST route and no exposure flag (subprocess, import-time) ────

_PROBE = '''
import json, os
os.environ["@@EXPOSURE_FLAG@@"] = "1"   # the removed flag — must change nothing
import tortoise.transport as tr
from tortoise.hosted_api import app as hosted_app
from tortoise.selfhost_api import router
print(json.dumps({
    "has_flag_fn": hasattr(tr, "@@EXPOSURE_FN@@"),
    "hosted_routes": [getattr(r, "path", None) for r in hosted_app.routes],
    "selfhost_routes": [getattr(r, "path", None) for r in router.routes],
}))
'''.replace("@@EXPOSURE_FLAG@@", _EXPOSURE_FLAG).replace("@@EXPOSURE_FN@@", _EXPOSURE_FN)


def _probe() -> dict:
    proc = subprocess.run([sys.executable, "-c", _PROBE],
                          capture_output=True, text=True, cwd=str(_REPO_ROOT))
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_n4_no_ask_rest_route_on_either_surface(monkeypatch):
    """RED mutation: restore ``_register_ask_route()`` (hosted) or the
    ``@router.post("/ask")`` handler (self-host) → the route appears.

    Run in a SUBPROCESS with the removed exposure flag set to its ON value,
    so the import-time registration the old gate performed would have fired.
    The predicate
    matches the FULL path AND any ``/ask`` suffix — a self-host router carries
    the ``/v1`` prefix, so a bare ``"/ask"`` membership test would be
    tautologically true (verified by mutation)."""
    probe = _probe()

    def _has_ask(paths: list) -> bool:
        return any(p == _ASK_ROUTE or (p or "").endswith("/ask") for p in paths)

    assert not _has_ask(probe["hosted_routes"]), probe["hosted_routes"]
    assert not _has_ask(probe["selfhost_routes"]), probe["selfhost_routes"]


def test_n5_exposure_flag_no_longer_exists(monkeypatch):
    """RED mutation: re-introduce the ask exposure gate fn in transport.py →
    the ``hasattr`` half fails. The BEHAVIOURAL half (below) is what stops a
    pure rename passing: with the flag set, the surfaced behaviour is
    unchanged — no route, still 404."""
    probe = _probe()
    assert probe["has_flag_fn"] is False, \
        "the #2013 exposure gate was removed with the surface (#3849)"


def test_n5_flag_on_changes_nothing_behaviourally(monkeypatch, tmp_path):
    """Flag set to the old ON value: the self-host REST surface still 404s."""
    from tests.test_selfhost_rest import _client_for_env

    monkeypatch.setenv(_EXPOSURE_FLAG, "1")
    tc = _client_for_env(monkeypatch, tmp_path)
    with tc:
        r = tc.post(_ASK_ROUTE, json={"question": "anything"})
    assert r.status_code == 404, r.status_code


# ── N6: the eval measures the SHIPPED reader (single-sourced prompt) ───────

def test_n6_eval_reexports_the_shipped_prompt_objects():
    """RED mutation: copy the prompt text into the eval lane (a literal in
    ``tools/longmem_eval/reader.py``) → the identity assertion fails."""
    import tools.longmem_eval.reader as eval_reader
    import tortoise.reader as reader

    assert eval_reader._SYSTEM_PROMPT is reader._SYSTEM_PROMPT, \
        "the eval must re-export the shipped prompt object, not a copy"
    assert eval_reader.system_prompt_for is reader.system_prompt_for


def test_n6_lane_call_sends_the_shipped_system_prompt(monkeypatch):
    """The executed half: a real lane call sends the shipped reader prompt.

    RED mutation: inline a prompt literal into the lane's reader call → the
    captured system prompt no longer equals ``system_prompt_for(qtype)``."""
    import tortoise.ask_lane as al
    import tortoise.reader as reader
    from tests.test_ask_sdk import _new_sdk

    sdk = _new_sdk()
    cap = _CapturingReader()
    al._reset_ask_reader_cache_for_tests()
    try:
        _seed(sdk)
        monkeypatch.setattr(al, "_default_ask_reader_factory", lambda: cap)
        result = al.run_ask_lane(sdk, "what is the gym schedule?",
                                 question_date="2026-08-29")
        assert cap.calls == 1
        assert cap.last_system == reader.system_prompt_for(result["question_type"])
        assert reader._SYSTEM_PROMPT in (cap.last_system or "")
    finally:
        sdk.close()
        al._reset_ask_reader_cache_for_tests()


def test_10539_lane_sends_counting_discipline_for_an_aggregative_question(monkeypatch):
    """The WIRING half of #10539 — the half that is actually the fix.

    The composer gaining an aggregation clause is worthless if the ask lane
    stops composing through it, and that is exactly the failure this issue
    closes: #2521 shipped an aggregative detector whose only consumer was the
    eval lane, so no reader ever saw counting discipline. A unit test on the
    composer cannot see that — reverting `ask_lane.py`'s reader call to the
    bare `system_prompt_for(qtype)` leaves every one of them green.

    RED mutation: revert the lane's reader call to `system_prompt_for(qtype)`
    → the captured wire system prompt no longer carries `_AGGREGATION_FRAGMENT`,
    while the non-aggregative control question still matches exactly.
    """
    import tortoise.ask_lane as al
    import tortoise.reader as reader
    from tests.test_ask_sdk import _new_sdk

    sdk = _new_sdk()
    cap = _CapturingReader()
    al._reset_ask_reader_cache_for_tests()
    try:
        _seed(sdk)
        monkeypatch.setattr(al, "_default_ask_reader_factory", lambda: cap)
        # aggregative: this resolves to `multi-session`, the DOMINANT affected
        # class (multi-session AND aggregative), so the lane sends the
        # aggregation clause stacked on `_MULTI_SESSION_FRAGMENT`. Exercising it
        # here through the real lane is deliberate — that combination is what a
        # fresh review found unmeasured, and it is the case where the two
        # fragments must be coherent rather than contradictory.
        q = "How many gym sessions did I have on Monday?"
        result = al.run_ask_lane(sdk, q, question_date="2026-08-29")
        assert cap.calls == 1
        assert reader.detect_question_type(q) == "multi-session"
        assert cap.last_system == reader._system_prompt_for_question(
            result["question_type"], q)
        assert reader._AGGREGATION_FRAGMENT in (cap.last_system or ""), \
            "the lane sent an aggregative question without counting discipline"
        # the combined prompt carries BOTH clauses and the precedence rule that
        # reconciles them (a later mention is the same event only if it refers
        # back to the same occurrence)
        assert reader._MULTI_SESSION_FRAGMENT in (cap.last_system or "")
        assert "refers back to the same occurrence" in (cap.last_system or "")
    finally:
        sdk.close()
        al._reset_ask_reader_cache_for_tests()


def test_10539_lane_sends_no_counting_discipline_for_a_non_aggregative_question(monkeypatch):
    """The control: the conditional clause must not leak into ordinary
    questions, or the change would buy its two red cases by making every
    prompt aggregative."""
    import tortoise.ask_lane as al
    import tortoise.reader as reader
    from tests.test_ask_sdk import _new_sdk

    sdk = _new_sdk()
    cap = _CapturingReader()
    al._reset_ask_reader_cache_for_tests()
    try:
        _seed(sdk)
        monkeypatch.setattr(al, "_default_ask_reader_factory", lambda: cap)
        result = al.run_ask_lane(sdk, "what is the gym schedule?",
                                 question_date="2026-08-29")
        assert cap.calls == 1
        assert reader._AGGREGATION_FRAGMENT not in (cap.last_system or "")
        assert cap.last_system == reader.system_prompt_for(result["question_type"])
    finally:
        sdk.close()
        al._reset_ask_reader_cache_for_tests()


# ── N7: the lane's hosted-mode refusal (the one semantic change in the move) ─

def test_n7_lane_refuses_a_hosted_client(monkeypatch):
    """RED mutation: restore the removed ``_post_ask`` delegation (``return
    sdk._post_ask(...)``) in ``run_ask_lane`` → no raise here.

    The hosted branch is the ONE semantic change in the pipeline move: the old
    ``TortoiseSDK.ask`` delegated to ``_post_ask`` when ``TORTOISE_API_URL``
    was set; the eval-only lane refuses instead, because the hosted ``/v1/ask``
    route it delegated to no longer exists. ``run_ask_assembled``'s refusal is
    pinned in ``tests/test_assembly_sdk.py::test_hosted_delegated_client_raises``;
    this pins the ``run_ask_lane`` half (the autouse fixture deletes the var, so
    without this test nothing reaches the branch)."""
    import tortoise.ask_lane as al
    from tests.test_ask_sdk import _new_sdk
    from tortoise.exceptions import AskRetrievalUnavailable

    sdk = _new_sdk()
    try:
        monkeypatch.setenv("TORTOISE_API_URL", "https://example.test")
        with pytest.raises(AskRetrievalUnavailable):
            al.run_ask_lane(sdk, "what is the gym schedule?")
    finally:
        monkeypatch.delenv("TORTOISE_API_URL", raising=False)
        sdk.close()
