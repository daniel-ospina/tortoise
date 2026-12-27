"""#10084 — the `graph` description states the argument is OPTIONAL, with no omit imperative.

#17513: the detailed operational rules now live once in
`mcp_server._MCP_INSTRUCTIONS` (the per-session `initialize.instructions`);
`GRAPH_ARGUMENT_DESCRIPTION` keeps a compact <= 180-char self-sufficient guard
for hosts that ignore instructions, and the total `tools/list` payload is pinned.

The measurement behind this file: on the ChatGPT venue a `tortoise_create_point`
carrying a `graph` argument is refused client-side —

    This tool call was blocked by OpenAI's safety checks. Please double check
    what you are sending.

— while the SAME call with the argument omitted creates the point. Two forms were
blocked, and one of them was `graph="default"`, which our own schema described as
"the same no-op" as omitting: we were telling the model that a redundant routing
argument was an equivalent way to say nothing.

The model builds the call payload from this description, so the description is
the one lever that acts BEFORE the venue sees the call. It now states what
`graph` being OPTIONAL means — omission is legal and, for a workspace
credential, lands on the default graph — and it no longer INSTRUCTS omission as
the form to send: `tortoise_list_graphs()` returns flat names with no
`is_default`, so in a workspace with two or more graphs an "omit it" rule makes
the model guess, and the guess such a rule rewards is the default graph
(#10504 re-brief, `NOT-A-DECISION(10504, …optional-graph form)` — compliance
with #9340's recorded "optional `graph` argument, defaulting to the workspace's
default graph", not a reopen of it). ⛔ This changes what the model is TOLD TO
SEND, never what the surface ACCEPTS: `graph` is still advertised, still
optional, still `string`, and still honoured on every tool that had it (#9340
stands — the argument is what makes the target legible at the call site, and a
caller who needs a second graph still has to send it).

What this file does NOT claim: that the venue will now pass a write that carries
`graph` anyway. The venue's filter is a policy decision on their side.

Two reports recorded on #10084 (comment `2026-11-01T05:58:54Z`) say the SAME
error also hits write calls with **no** routing argument, and the same tool
definitions served from two different domains (`community.openai.com` threads
1384381 — prod `.com` blocked, QA `.net` succeeded — and 1407832). ⛔ Those are
OTHER servers' reports, not this repo's measurement: OUR graph-free control write
SUCCEEDED (point `1a17966af61-e7dfb7eeea90`), so a graph-free write path provably
exists on this venue. That is why this change is a lever on what the model is TOLD
to send and never a demonstrated bypass — if graph-free writes were blocked here
too, the re-brief would buy nothing.
"""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from tortoise import mcp_server
from tortoise.tool_registry import GRAPH_ARGUMENT_DESCRIPTION, GRAPH_ARGUMENT_EXCLUDED


def _advertised() -> dict[str, dict]:
    return {t.name: t.parameters for t in asyncio.run(mcp_server.mcp.list_tools())}


def _props(name: str) -> dict:
    return (_advertised()[name].get("properties") or {})


def _graph_rules() -> str:
    """The moved `graph` rules — served once in `initialize.instructions` (#17513)."""
    text = mcp_server._MCP_INSTRUCTIONS
    return text[text.index("Optional graph to act on:"):text.index("Accepts")]


# ── what the model is told to send ─────────────────────────────────────────


def test_the_description_states_the_parameter_is_optional_not_a_drop_tactic():
    """The 2026-11-02 re-brief: the text states the FACT #9340 decided (`graph` is
    optional, omission lands on the default) and never instructs omission as the
    form to send. The imperative it replaces made a model in a ≥2-graph workspace
    GUESS — `tortoise_list_graphs()` carries no `is_default` — and the guess it
    rewarded landed the write on the default graph.

    ⛔ The HEAD is pinned by its SENTENCE SET and by a HEDGE BLOCKLIST, not by a
    phrase blocklist. A blocklist of historical wordings only catches what we
    thought of; a count of sentences only catches an ADDED sentence — and the most
    natural way to soften a rule is to append a hedge INSIDE an existing one (“…;
    when in doubt, leave it out”), which neither reds. So all three are pinned:
    sentence count, the fact-bearing sentences, and any drop-the-argument hedge."""
    head = _graph_rules()
    sentences = [s for s in re.split(r"(?<=\.)\s+", head.strip()) if s]
    assert len(sentences) == 6, sentences
    assert sentences[0] == "Optional graph to act on: this parameter MAY be omitted.", sentences[0]
    assert "that is what omission MEANS, not a form to prefer" in sentences[1], sentences[1]
    assert "never permission to drop the argument" in sentences[2], sentences[2]
    for hedge in ("leave it out", "when in doubt", "drop it", "don't send",
                  "do not send", "omit it", "should omit", "must omit"):
        assert hedge not in head.lower(), (hedge, head)
    assert "OMIT IT" not in head, head
    assert "that is the form to send" not in head, head


def test_the_rationale_lives_once_in_the_server_instructions_not_on_every_tool():
    """WHY `graph` is optional belongs in the server `instructions` field (sent
    once per session), not in the parameter description, which is COPIED onto
    every advertising tool (#10084 review P2: the description had grown 631 →
    1671 chars, ~+73 KB of tool payload per client turn on the one venue where
    the payload is what gets refused).

    The fact is not dropped, only de-duplicated — so the model still learns the
    reason, and a future editor cannot quietly re-inline it."""
    rationale = (
        "It is optional because a graph is working context, not an identity, so "
        "the target is stated per call rather than bound into the connection (#9340).")
    assert rationale in mcp_server._MCP_INSTRUCTIONS, mcp_server._MCP_INSTRUCTIONS
    assert "working context, not an identity" not in GRAPH_ARGUMENT_DESCRIPTION, (
        "the rationale is back in the per-tool string — it is paid once per "
        "advertising tool in every client payload")


def test_the_description_stays_within_its_measured_budget():
    """The parameter description is served ONCE PER ADVERTISING TOOL — measured
    at >60 tools — so its length is a payload cost, not a style preference, and
    it is paid on the venue #10084 is about (a client-side refusal of the JSON
    tool schema / call payload).

    The budget is 180 characters (#17513): the parameter is copied onto every
    advertising tool, while the detailed rules and rationale live once in
    `_MCP_INSTRUCTIONS`. Anything larger needs a deliberate edit here, with its
    delta stated, rather than one more explanatory paragraph."""
    assert len(GRAPH_ARGUMENT_DESCRIPTION) <= 180, (
        f"{len(GRAPH_ARGUMENT_DESCRIPTION)} chars exceeds the 180 budget — move "
        "explanatory rules into `_MCP_INSTRUCTIONS`")
    assert "org_<workspace>_<graph_id>" not in GRAPH_ARGUMENT_DESCRIPTION
    assert "Optional graph to act on:" not in GRAPH_ARGUMENT_DESCRIPTION


def test_the_compact_description_is_self_sufficient_on_hosts_that_ignore_instructions():
    """ChatGPT/Claude.ai/Claude Desktop have been measured to ignore or
    discard `initialize.instructions`, so the per-tool string must still carry
    the operational guard by itself (#17513)."""
    compact = GRAPH_ARGUMENT_DESCRIPTION
    assert "Optional" in compact and "omit" in compact
    assert "default" in compact and "credential-bound" in compact
    assert "id/namespace/unique name" in compact
    assert "another hosted graph" in compact
    assert "Never drop a non-default graph if a host refuses" in compact
    for hedge in ("leave it out", "when in doubt", "drop it", "don't send",
                  "do not send", "omit it", "should omit", "must omit"):
        assert hedge not in compact.lower(), (hedge, compact)


def test_the_total_tools_list_schema_payload_stays_small():
    """Total `tools/list` payload regression pin (#17513).

    Measured before this change at the same serialization: 83,876 bytes
    (~20,969 tokens at 4 chars/token), of which 40,446 bytes were the
    1,492-char `graph` description copied onto 27 advertising tools.
    Measured after moving the rules into `_MCP_INSTRUCTIONS`: 47,993 bytes
    (~11,998 tokens), with 4,563 bytes of per-tool `graph` descriptions.
    The ceiling leaves room for normal tool growth but reds if the essay
    drifts back onto every parameter schema."""
    tools = asyncio.run(mcp_server.mcp.list_tools())
    serialized = [
        t.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)
        for t in tools
    ]
    payload = json.dumps(serialized, separators=(",", ":"), ensure_ascii=False)
    assert len(payload) <= 55_000, (
        f"tools/list payload grew to {len(payload)} bytes (ceiling 55,000); the "
        "per-tool `graph` description must stay compact")
    assert (len(payload) + 3) // 4 <= 14_000, (
        f"tools/list payload is ~{(len(payload) + 3) // 4} tokens (ceiling 14,000)")
    advertised = _advertised()
    graph_bytes = sum(
        len(json.dumps((props.get("properties") or {})["graph"]["description"],
                       ensure_ascii=False))
        for name, props in advertised.items()
        if name not in GRAPH_ARGUMENT_EXCLUDED
        and "graph" in (props.get("properties") or {})
    )
    assert graph_bytes > 0, "the per-tool `graph` description scan found nothing"
    assert graph_bytes <= 5_000, (
        f"the copied `graph` descriptions total {graph_bytes} bytes (ceiling 5,000)")


def test_the_description_sends_a_graph_that_is_not_the_default():
    """The rule is TARGET-based, not ask-based: a target established by a system
    prompt or an earlier turn still has to be sent."""
    head = _graph_rules()
    assert "NOT this workspace's default, SEND it" in head, head


def test_the_description_forbids_dropping_the_argument_to_get_a_write_through():
    """The anti-bypass clause. Without it the text TEACHES that a host refuses a
    routing argument, and the obvious retry after a block — drop `graph` — lands
    the write on the DEFAULT graph: #9340's silent-wrong-graph failure class."""
    head = _graph_rules()
    assert "Never drop `graph`" in head, head
    assert "including when a host has already refused an earlier call" in head, head


def test_the_description_does_not_claim_a_non_redundant_argument_is_safe():
    """The measured block was value-independent (a NON-EXISTENT graph id was
    refused the same way as the no-op), so a qualifier like "redundant" would
    read as permission for a routing argument the host refuses anyway."""
    head = _graph_rules()
    assert "redundant routing argument" not in head, head
    assert "whatever its value" in head, head


def test_the_host_observation_names_its_object_and_is_not_a_blanket_rule():
    """`carries a routing argument at all` was a BLANKET rule whose nearest-noun
    reading is "never send a routing argument" — the exact drop-the-argument
    bypass the anti-bypass sentence forbids. The claim is an observation about a
    WRITE carrying `graph`, so it must name the object and stay value-independent
    (#10084 review P2; the issue itself records the trigger as NOT established)."""
    head = _graph_rules()
    assert "a host may refuse a write call that carries `graph` whatever its value" in head, head
    assert "carries a routing argument at all" not in head, head
    # and it is an OBSERVATION, never an instruction to drop the argument
    assert "never permission to drop the argument" in head, head
    assert "do not send the redundant" not in head, head


def test_the_anti_bypass_clause_has_a_stop_condition():
    """The resend instruction is right (the venue's filter is intermittent), an
    UNBOUNDED one is not: without a terminal action a model facing a host that
    keeps refusing has no exit except the one the clause forbids — dropping the
    argument, which writes to the default graph instead (#10084 review P3)."""
    head = _graph_rules()
    assert "If the refusal repeats with the graph you were asked for" in head, head
    assert "never retry with `graph` dropped" in head, head


def test_the_omit_rule_is_qualified_for_a_graph_bound_credential():
    """OMISSION is "the default" only for an UNBOUND credential: on the
    `plan_graph_target(None) -> None` path `mcp_auth._get_org_sdk` opens a
    graph-bound key's OWN graph (`gid and ns`), so an unqualified "omission
    targets the default" tells a bound key's caller to omit its way into the
    WRONG graph — and the qualification is what the sibling `graph="default"`
    sentence already carries (#10084 review P3)."""
    head = _graph_rules()
    assert "for a workspace credential, omission targets the default" in head, head
    assert "graph-bound credential's omission stays on its own graph" in head, head


def test_the_no_op_equivalence_is_qualified_for_a_graph_bound_credential():
    """Omission and `graph="default"` are NOT the same call for a graph-bound
    credential: `mcp_auth.plan_graph_target` refuses it rather than re-pointing
    (pinned by `test_9340_graph_tool_argument.py::
    test_a_bound_credential_cannot_ask_for_the_default_graph`)."""
    head = _graph_rules()
    no_op_sentence = head[head.index('graph="default"') :]
    assert "graph-bound credential is refused rather than" in no_op_sentence, no_op_sentence
    assert "do not send the redundant" not in no_op_sentence, no_op_sentence


def test_the_description_still_carries_the_forms_that_are_accepted():
    """Optional is not omit-first: the accepted forms and the transport limits
    #9340 pins must survive the re-wording."""
    rules = mcp_server._MCP_INSTRUCTIONS
    assert "org_<workspace>_<graph_id>" in rules
    assert "HOSTED" in rules
    assert "namespace" in rules
    compact = GRAPH_ARGUMENT_DESCRIPTION.lower()
    assert "namespace" in compact and "unique name" in compact
    assert "hosted" in compact


# ── what the surface ACCEPTS is unchanged (no surface change) ──────────────


def test_the_blocked_write_tool_still_advertises_an_optional_string_graph():
    """The case the fix was built for: a WRITE tool whose `graph` used to be blocked.

    ⛔ The representative moved to `tortoise_create_entity` in #11609 lane P1, when
    `tortoise_create_point` retired forward into its `type="point"` arm: a retired
    name is served only through the #3883 shim, so `tools/list` — the population
    `_advertised()` reads — no longer carries it, and naming it here would be a
    `KeyError` on the retirement rather than on a missing `graph`. The container is
    the same KIND of caller (an `http_policy` write door) and it is where a
    migrating point-writer lands, so the property is asserted on the door that now
    answers it.
    """
    props = _props("tortoise_create_entity")
    assert "graph" in props, "removing it would be a surface change and would strand #9340"
    assert props["graph"] == {"type": "string", "description": GRAPH_ARGUMENT_DESCRIPTION}
    assert "graph" not in _advertised()["tortoise_create_entity"].get("required", [])


def test_every_advertising_tool_keeps_graph_optional_and_a_string():
    """The explicit-graph case is the one this fix must not break. A single tool
    that started REQUIRING the argument, or changed its type, would be a change
    to what the surface accepts."""
    advertised = _advertised()
    advertising = sorted(set(advertised) - GRAPH_ARGUMENT_EXCLUDED)
    # This is a FLOOR, not a count: it exists so the loop below cannot pass by
    # advertising `graph` on a handful of tools — i.e. by the SERVED list itself
    # collapsing, which the per-tool loop cannot see. It used to be a sliding literal
    # (`> 60`, then `> 55` after #11609 batch 1 archived four no-destination tools),
    # and a literal re-stales on every landed consolidation: #4282 Phase 2 retired
    # fourteen WRITE/MUTATE doors into six containers, and THIS population (the
    # HTTP-filtered view) moved 63 → 55 (13 of the 14 were `http_policy=True`;
    # `tortoise_dream` was stdio-only, so it was never in this population, while five of
    # the six containers are served — `tortoise_refresh_confidence` is stdio-only).
    # ⛔ The UNFILTERED registry moved 68 → 60 over the same wave, and the two figures
    # are NOT interchangeable (review finding, R2-1): the −13 + 5 filtered move and the
    # −14 + 6 unfiltered move coincide numerically but describe different sets, so
    # writing "filtered 68 → 60" lands on a number no population ever held. The SAME
    # phase's READ/QUERY half (#11609 batch A) then retired nine READ doors into five
    # containers — all nine doors were `http_policy=True`, and all five arriving
    # containers are served too — which moved this view 55 → 51 (the sixth READ
    # container, `tortoise_graph_overview`, was already in this population: #10914
    # landed it). A literal would have to be tuned again on the next batch.
    #
    # ⛔ So the floor is DERIVED from the LIVE population, and it is kept ABSOLUTE —
    # an equality against the registry cannot stand in for it (review finding, #12915):
    # `advertised ⊆ TOOL_REGISTRY`, so a registry that FAILED TO REGISTER shrinks both
    # sides together and the equality holds while the population collapses. The number
    # below is therefore a floor, and it is DERIVED, with its arithmetic recorded:
    #
    #   this view is the HTTP-filtered one (`_reset_ip_rate_limits` imports
    #   `tortoise.hosted_api`, which registers the HTTP tool transform on the shared
    #   `mcp` singleton): measured at origin/main (d741bd4) 59 unfiltered -> 54 filtered,
    #   and at the head lane E branched from 55 unfiltered -> 50 filtered (both
    #   populations move by the same −9 + 5 = −4, since all nine retired doors and all
    #   five arriving containers are `http_policy=True`). Of the six
    #   `GRAPH_ARGUMENT_EXCLUDED` names only three are in
    #   the filtered view (`tortoise_graph_set_recording`, `tortoise_list_graphs`,
    #   `tortoise_manage_sources`), so 50 − 3 = 47 advertising tools.
    #
    #   #11609's DOOR-RETIREMENT wave (lane E) then retired seven advertised doors into
    #   containers that were ALREADY in this population, so nothing arrives and the view
    #   moves 50 → 43. All SEVEN were `http_policy=True` — measured from the registry at
    #   origin/main, not assumed (a stdio-only door would have left this view untouched
    #   and the floor would be 41, not 40). So 43 − 3 = 40 advertising tools.
    #
    #   #11609 P2's CONFIDENCE ARMS then retired two MORE `http_policy=True` doors into a
    #   container already in this population: the view moves 43 → 41 and the advertising
    #   floor moves with it, 41 − 3 = **38**.
    #
    #   ⛔ These are TWO populations and the terms do not cross (review finding, #12951):
    #   the unfiltered registry (59 → 55) and the filtered view (54 → 50) differ by the
    #   FIVE `http_policy=False` rows (`expand_relationships`,
    #   `index_sources_from_directory`, `mine_knowledge_from_directory`, `org_create`,
    #   `refresh_confidence`). Writing "59 → 50" mixes a base of one population with a
    #   head of the other and lands on a number no population has.
    #
    #   The SIBLING derivation in tests/test_ask_eval_only.py gives the same population
    #   from the other direction: 63 - 13 + 5 = 55 filtered at `origin/main`, then
    #   55 - 9 + 5 = 51 after #11609 batch A, then 59 - 7 + 6 = 58 and -9 + 5 again on
    #   the re-cut; it converges on the SAME 50 measured here. ⛔ The UNFILTERED total is a
    #   DIFFERENT sum and must not reuse those terms: 68 - 14 + 6 = 60, - 7 + 6 = 59 at
    #   origin/main, - 9 + 5 = 55 at the head lane E branched from (48 at this head).
    #   Stating either one's net as if both
    #   populations were the same hides a real `http_policy=False` row behind a
    #   coincidence.
    # 48 -> 46 when #11609 lane P1 retired the two POINT-shaped doors (`create_point`,
    # `diary_write`) — both were `http_policy=True` and neither brought a container row,
    # because `create_entity` absorbs them as ARMS on a tool already in this population —
    # and 46 -> 44 when #11609 P2 retired `compute_confidence`/`recall` into
    # `check_confidence` the same way (both `http_policy=True`, no container row).
    #
    #   #11609 lane P6 retired FOUR more `http_policy=True` doors in two units, NEITHER
    #   bringing a container row: the `rest_spec` pair (`issue_insight`, `session_context`
    #   → `search_knowledge(mode="issue_insight")` / `check_confidence(session=True)`) and
    #   the DELETE pair (`delete_point`, `delete_entity` → the `tortoise_delete` entry the
    #   #9660 ruling KEEPS). The FILTERED view this assertion measures moves 39 - 4 =
    #   **35** (measured from the registry at this head: 40 live, 35 with `http_policy`),
    #   and the advertising floor with it: 35 - 3 = **32** — the three
    #   `GRAPH_ARGUMENT_EXCLUDED` names in this view are unchanged by P6, so the exclusion
    #   term does not move.
    #
    #   ⛔ #11609 lane P7 (the tail batch) moves the POPULATION but NOT this floor, and
    #   the two terms are separate events rather than a coincidence to reuse: P7 retired
    #   five `http_policy=True` doors (`create_edge`, `create_operator`, `events_poll`,
    #   `delete`, `list_graphs`) and registered four `http_policy=True` targets
    #   (`poll_events`, `delete_knowledge`, `get_historical_knowledge`,
    #   `link_entities`), so the population moves 35 - 5 + 4 = **34** (measured here).
    #   The ADVERTISING view stays 34 - **2** = 32 because one of the three excluded
    #   names in it was `tortoise_list_graphs` ITSELF: it left the population with the
    #   door, so it no longer needs an exclusion and the exclusion term moves 3 -> 2.
    #   That is why the floor below is still exactly 32 while the population floor
    #   moved to 34 — carrying 35 - 3 = 32 over unchanged would have left the right
    #   number behind the wrong mechanism.
    #
    #   ⛔ #11609 lane P11 (the nine envelope doors) moves BOTH terms by departing only:
    #   `search`, `search_sessions`, `suggest_entry_points`, `list_batches`,
    #   `list_namespaces`, `diary_read`, `check_structure` and `calibrate_summary` were
    #   `http_policy=True` and all eight retired into containers ALREADY in this view (no
    #   container row arrives), so the population moves 34 - 8 = **26** (measured here).
    #   `expand_relationships` was the ninth door and is `http_policy=False`, so it left
    #   this population untouched — it moved the UNFILTERED census instead, which is why
    #   the two numbers must be derived separately. The exclusion term stays at 2 (the
    #   two excluded names still in the view are `graph_set_recording` and
    #   `manage_sources`; `list_graphs` left in P7), so the advertising floor moves
    #   34 - 8 - 2 = **24**.
    #   ⛔ #11609 lane P12 (the last three doors) departs ONE more and registers
    #   NOTHING: `tortoise_query` was `http_policy=True`, so the population moves
    #   26 - 1 = **25** (measured here). `tortoise_org_create` — the lane's other
    #   archive — was `http_policy=False` (it answered stdio only and its handler
    #   returns the -32004 HTTP-exclusion refusal), so it is not in this population at
    #   all and does not move this number OR the exclusion term: the two excluded names
    #   in this view are still `graph_set_recording` and `manage_sources`. The
    #   advertising floor therefore moves 25 - 2 = **23**, and `tortoise_ingest` — the
    #   door P12 left standing — is in both populations and moves neither.
    #   ⛔ #14919 archived that last door, and unlike `tortoise_org_create` it WAS
    #   `http_policy=True`, so it moves the population 25 -> **24** and leaves the
    #   exclusion term at 2 — the floor moves 24 - 2 = **22**.
    assert len(advertising) >= 22, (
        f"the advertising population collapsed to {len(advertising)} tool(s) — expected "
        "at least 22 (24 HTTP-filtered live tools minus the 2 excluded names in that "
        "view); a lower number means the registry lost entries, not that a pin moved")
    # …and the served view must BE that population, name for name, so a name that is
    # registered-but-unserved is caught too (the floor above cannot see a substitution).
    from tortoise.tool_registry import TOOL_REGISTRY

    http_population = {t.name for t in TOOL_REGISTRY if t.http_policy}
    assert set(advertised) <= http_population, (
        "the served list carries names the registry does not declare as http_policy — "
        f"served-only={sorted(set(advertised) - http_population)}")
    # 50 until #11609's door-retirement wave retired seven `http_policy=True`
    # doors into containers already in this population (50 − 7 = 43), then 43 − 2 = 41
    # when #11609 lane P1 retired the two POINT-shaped doors the same way, and 41 − 2 = 39
    # when #11609 P2's confidence arms retired `compute_confidence`/`recall` into
    # `check_confidence` the same way, then 39 − 4 = **35** when #11609 P6 retired its four
    # `http_policy=True` doors in two units (the `rest_spec` pair and the DELETE pair, both
    # into containers already in this population — no container row in either, so nothing
    # arrives and the view moves by exactly the four departures). A floor, for the same
    # reason as the one above: an
    # equality would move with a collapsed
    # registry and pass over it.
    # #11609 lane P7 (this tail batch) both RETIRES and REGISTERS, which no earlier wave
    # did: 35 - 5 retired `http_policy=True` doors + 4 registered `http_policy=True`
    # targets = **34**, measured from the registry at this head and NOT inferred from the
    # retired/live census (a door that was stdio-only would leave this population
    # untouched while still moving that census). A floor, for the same reason as the one
    # above: an equality would move with a collapsed
    # registry and pass over it.
    # #11609 lane P11 retires eight `http_policy=True` doors and registers NOTHING, so
    # 34 - 8 = **26**, measured the same way at this head (see the advertising derivation
    # above; the ninth door, `expand_relationships`, is `http_policy=False` and is not in
    # this population at all). #11609 lane P12 then archives `tortoise_query`, the ONE door
    # of its three that was `http_policy=True` (`org_create` was stdio-only), so 26 - 1 =
    # **25** — measured here, and the same single departure that moved the advertising
    # floor above from 24 to 23.
    # ⛔ #14919 archives the third of P12's doors, `tortoise_ingest`, and it WAS
    # `http_policy=True` — so this population moves 25 - 1 = **24**, the same departure
    # that moved the advertising floor above from 23 to 22.
    assert len(http_population) >= 24, (
        f"the registry's http_policy population collapsed to {len(http_population)}")
    for name in advertising:
        schema = advertised[name]
        props = schema.get("properties") or {}
        assert "graph" in props, (
            f"{name} stopped advertising `graph` — a caller that needs a second "
            "graph could no longer name it at the call site (#9340)")
        assert props["graph"]["type"] == "string", name
        assert props["graph"]["description"] == GRAPH_ARGUMENT_DESCRIPTION, name
        assert "graph" not in (schema.get("required") or []), (
            f"{name} started requiring `graph` — that is a surface change")


def test_the_excluded_tools_still_do_not_advertise_it():
    advertised = _advertised()
    for name in sorted(GRAPH_ARGUMENT_EXCLUDED & set(advertised)):
        assert "graph" not in (_props(name)), (
            f"{name} names its graph explicitly and must not advertise `graph`")


@pytest.mark.parametrize("value", ["default", "org_ws_gid", "a-unique-name"])
def test_an_explicit_graph_survives_the_pop_and_is_not_swallowed(value):
    """`_take_graph_argument` POPS the key (and refuses it on a
    `GRAPH_ARGUMENT_EXCLUDED` tool) — it neither resolves nor authorises: that is
    `_resolve_graph_argument` → `mcp_auth.plan_graph_target`, pinned in
    `tests/test_9340_graph_tool_argument.py`. What this pins is narrower and real:
    the re-briefed description changes what the model is TOLD to send, so the
    pop must still hand the advertised value on instead of swallowing it."""
    arguments = {"kind": "Observation", "content": "x", "graph": value}
    taken = mcp_server._take_graph_argument("tortoise_create_point", arguments)
    assert taken == value, taken
    assert "graph" not in arguments, arguments
