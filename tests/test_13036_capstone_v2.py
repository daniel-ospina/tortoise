"""#13036 capstone V2 — the SURVIVING tools return a **correct payload**.

WHAT THIS FILE OWNS, AND WHAT IT DELIBERATELY DOES NOT
======================================================

``#13036`` is the capstone over the 27/40 surface (owner ruling 2026-09-18,
``pr=4120``). It is split into separate rows so that a green row cannot stand in for
a row nobody ran:

* **V1** — every target's *inputs* are reachable from the owning tool.
* **V2** — *(this file)* every surviving tool returns a **correct payload** for a
  valid request.
* **V3** — retired names still answer through the #3883 warning shim.
* **V4** — no absorbed capability was dropped.
* **V5** — ontology conformance.
* **V6** — drift gates.

Two layers were already proven before this file existed and are **not re-derived
here**:

1. **Bindings.** A probe resolves a handler for every live tool and invokes it with
   the SDK seam patched. Result on the head this file was written against:
   **40 live, 0 broken, 2 refused**. That row is about *resolution* — it says
   nothing about whether the resolved handler answers correctly.
2. **Transport.** ``tests/test_mcp_http.py`` serves the tools through authenticated
   MCP and asserts *advertised == served* (122 passed). That row is about *the
   door* — it proves the right set of names is reachable, not that a name's
   payload is right.

So the gap V2 closes is exactly: **a tool that resolves and is advertised, but
answers the wrong thing.** A resolver cannot see that; ``advertised == served``
cannot see that; only asserting the payload can.

WHY A PAYLOAD ASSERTION AND NOT A STATUS ASSERTION
==================================================

``tests/test_11609_read_containers.py`` and ``..._write_containers.py`` prove
*dispatch* by substitution: every discriminator value reaches its own door. They
use **no database** and assert ``{"door": label}`` — deliberately, because routing
is what a container changes there.

A dispatch test and a payload test fail on disjoint regressions. Substitution
catches "``kind='source'`` calls the wrong door". It cannot catch "the source door
returns ``[]`` because the query lost its ``WHERE``" — the door was right, the
answer was empty, and the container test is green either way. That is the failure
mode this file exists for, and it is why **every assertion below reads the seeded
content out of the answer** rather than asserting a status code, ``isError``, or
"it returned a dict".

That is also the answer to the EXTERNAL question the lane brief posed ("is a
'returns 200' assertion worth anything without a payload assertion?"): no. A
transport-level success is a statement about the envelope; the contract a caller
depends on is the payload inside it, so a contract test asserts the payload. One
seeded request per tool is therefore **not** enough on its own for a *container* —
a container's contract is *per discriminator value*, because each arm is a
different query behind one name. Hence requirement 3 below.

THE SEED
========

One embedded store, seeded once per test, holding the minimum real content every
read needs:

* two claims (a ``:Point`` each),
* one object, one subject, one event,
* one source,
* one operator between two claims (``IMPL``),
* one agent session (an ``AgentSession`` Event — the kind ``get_session`` reads),
* one topic OBJECT plus a ``decision`` Point ``aboutObject``-linked to it (for the
  ``check_confidence(topic=...)`` arm, which resolves the topic as an ENTITY and
  walks that edge — a Point carrying a ``topic=`` PROPERTY is not a topic),
* one calibrated claim (for the ``check_confidence(claim_id=...)`` happy path),
* one orphan ``useCase`` (a live chain point with no parent JTBD, so the
  ``structure_check`` validator has a violation to REPORT — without it that arm's
  correct answer is ``[]`` and it pins nothing),
* one ingested bundle (so ``list_knowledge(kind='batch')`` and ``list_batches``
  read a real batch id back; an unseeded batch set carries no payload at all over
  this transport, which is indistinguishable from a broken seam).

Assertions read these ids back out of the answers. A payload is "correct" when it
contains the thing we seeded — not when it is merely non-empty.

UNDRIVEN TOOLS ARE RECORDED, NEVER PASSED
=========================================

Four live tools refuse at the tenant HTTP transport by design (filesystem-walk and
provisioning vectors). They cannot be driven for a PAYLOAD through this fixture, so
they are listed in ``UNDRIVEN`` with the reason, and
``test_every_live_tool_is_accounted_for`` asserts the union covers the registry
exactly. A tool added without a case fails that test — the surface cannot grow
silently past this row. An ``UNDRIVEN`` entry is **not** a pass, and this file does
not claim those tools' payloads.

⛔ "Cannot be driven" is a claim about the TRANSPORT, so it is MEASURED, not
asserted from a registry row (`#13886` r6, F1). Each entry carries a valid probe in
``_UNDRIVEN_PROBE_ARGS`` and ``test_every_undriven_tool_is_REFUSED_by_the_tenant_
door`` drives it, expecting the ``-32004`` HTTP-exclusion refusal — the same shape
the ``dream_health`` section gap already had. The accounting test binds the set in
BOTH directions (``UNDRIVEN ⊆ http_policy=False``), because the pre-r6 bind ran one
way only: a tool whose row flipped to ``http_policy=True`` stayed in ``UNDRIVEN``,
became servable over HTTP, and every assertion in this file stayed green.

THIS SUITE WAS PROVEN ABLE TO FAIL (mutation record)
====================================================

A payload suite that has never reddened is an untested test. Two mutations were
applied to ``tortoise/mcp_server.py``, observed red, and reverted — the tree was
confirmed clean between them:

1. **Right door, right TYPE, empty payload.** ``tortoise_list_knowledge`` returned
   ``[]`` for ``kind='source'`` before delegating — the exact "the query lost its
   ``WHERE``" failure this row exists for, and one that a dispatch/substitution
   test and an ``advertised == served`` test both pass. Reddened
   ``test_source_kind_contains_the_seeded_source`` (``AssertionError: []``) and
   **only** that test — the neighbouring ``pointkinds`` case stayed green, so the
   assertion is targeted rather than blunt.
2. **Right door, right shape, WRONG NODE.** ``tortoise_get_entity(type='point')``
   returned the seeded node's properties with its ``id`` replaced by
   ``"wrong-id-not-the-seeded-one"``. Reddened both
   ``test_each_type_arm_returns_the_seeded_node[point…]`` **and**
   ``test_entity_write_returns_an_id_the_get_lane_reads_back[point…]`` — which is
   what makes the write→read direction an IDENTITY assertion and not merely a
   "something came back" assertion.

Neither mutation was a crash or an exception: both returned a well-formed payload
of the correct type. That is the point. A suite that only catches crashes cannot
see the failure class this row owns. Mutation 1 was re-run after the review
round below and still reddened exactly one test.

WHAT A REVIEW ROUND CHANGED (and why it is recorded here)
=======================================================

A fresh-context review found that the first draft contained assertions a broken
implementation could satisfy. They are fixed, and the fixes are the reason several
tests assert COUNTS and IDS rather than "no error":

* ``mine_knowledge_from_session`` sent ``items`` as a list of STRINGS. The item
  contract is ``{wing, room, content}`` dicts, so the call was REFUSED (-32008) and
  the only assertion ("not the stdio-only error") passed on that refusal — a tool
  counted as covered while its write arm was never exercised. It now sends a dict,
  asserts ``filed == 1``, and asserts the re-send is a DUPLICATE.
* ``calibrate_summary``, five of six ``search_knowledge`` ``mode=`` arms, and the
  ``session``/``topic``/``recompute`` confidence arms asserted ``out is not None``
  or ``isinstance(out, (list, dict))`` — satisfied by every branch the payload
  helper can return. Each now asserts its own shape and seeded content. ⛔ That
  sentence was FALSE of ``topic`` and ``recompute`` when it was written: the next
  review round found both still unable to fail (an unreachable ``None`` guard on
  ``recompute``, and a ``topic`` arm whose empty answer was a SEED-shape mismatch
  recorded as a measurement). Both are fixed in the round whose record sits at
  ``ARM_GAPS``, and only now is this claim true of the code.
  ⛔ It was ALSO false of ``issue_insight``, which asserted two key NAMES until
  the r6 round: ``{"has_prior": False, "data_points": []}`` passed it. It now
  asserts the seeded claim inside ``data_points`` — so read the sentence as "every
  arm here reads seeded content out of its own shape", which is what the code now
  does, rather than as a claim about when it became true.
* ``source_reliability`` used ``out.get("url", <seed>)``, whose default made a
  payload MISSING the field pass. It now has no default.
* ``create_edge``, ``write_question`` and ``record_decision`` asserted only "no
  error". ``ingest({})`` in particular returned a CONSTANT batch id with all-zero
  counts, so an empty bundle proved nothing. ``write_question`` and
  ``record_decision`` now assert counts and ids AND read the write back through the
  get lane; ``create_edge`` asserts the relation and both endpoints out of the
  tool's own reply plus the ``created`` flag, which is NOT a readback and whose
  flag reports RESOLUTION, not a new row (see its docstring). ⛔ NOT
  four any more: `ingest`'s case left with its door when `#14919` archived
  `tortoise_ingest` — it is not live, so it is outside this file's population — and
  what it asserted lives on in TWO places, because the deleted case claimed two
  different things: ``tests/test_11609_door_retirement.py``
  (``TestTheDroppedDoorsDestinationIsMeasured`` — the REST route EXISTS, calls the
  approved ``write_knowledge_batch``, and resolves the tenant from the target), and
  ``tests/test_14919_rest_ingest.py::test_the_route_writes_the_same_bundle_the_door_did``
  (the receipt counted the bundle AND the created id is readable back) — #15367.
* The ``graph_overview`` section table used ``isinstance(out, dict)``, which
  ``{"error": …}`` also satisfies — for ``taxonomy``, ``tags``, ``stale``,
  ``graphs`` and ``namespaces`` that was the ONLY assertion. Error envelopes are
  now excluded explicitly and those arms assert content.
* ``create_entity``'s 6th arm (``type='diary'``) was undriven — diary points were
  seeded through the SDK, bypassing the transport. It now round-trips through
  ``list_knowledge(kind='diary')``.

Two things the review surfaced that are NOT fixed here, because they are not this
row's to decide, and are recorded instead of absorbed:

* ``tortoise_expand_relationships`` declares ``http_policy=False`` yet answers over
  the tenant HTTP surface — tracked in **#13170**, which predates this row; this
  suite is independent confirmation and deliberately does not file a peer issue
  (see ``HTTP_POLICY_DISAGREEMENTS``). A new
  ``test_every_http_excluded_tool_is_accounted_for`` binds the file to
  ``http_policy`` so the registry is the authority and this cannot drift silently.
* ``approve_merge``'s success arm and ``manage_sources(enable)`` cannot be driven
  on this lane — see ``ARM_GAPS``. They are recorded as gaps, never as passes.
  (``check_confidence(topic=)`` was in that list and is NOT a gap: the arm resolves
  the topic as an ENTITY and reads the ``decision`` Points ``aboutObject``-linked to
  it, so the seed now carries that shape and the payload is asserted as that chain
  — the earlier entry measured a seed defect, not the arm.)

A SECOND REVIEW ROUND (r6) — what it changed
============================================

Six more of the same class, each fixed here and each MEASURED before the fix:

* ``_tool_payload`` manufactured the answer it was supposed to distinguish. Zero
  content blocks + no ``structuredContent`` + ``isError: false`` became ``[]``, and
  a bare-string refusal became a ``{"_text": …}`` dict — so a broken seam could
  satisfy an empty-collection arm, and a TEXT refusal could satisfy a dict arm.
  The transport helper now returns an explicit ``_NoPayload`` sentinel (neither a
  list nor a dict) and a ``_PlainText`` ``str`` subclass, and the one arm that
  really answers nothing (``get_entity(type='governance')``) asserts that wire
  shape instead of the helper's fallback.
* ``UNDRIVEN`` was prose: nothing drove the four excluded tools, and the
  ``http_policy`` bind ran one way. Both directions are asserted now, and each
  entry is PROBED for its ``-32004`` refusal.
* Four arms asserted a shape and stopped: ``check_structure`` (an empty list),
  ``review_link_candidates`` (two key names), ``check_connection`` (`{}` is a
  dict) and ``graph_set_recording`` (``graph_id == graph_id``, i.e. `None ==
  None`). Each now reads seeded content out of its own payload — the seed grew an
  orphan ``useCase`` for the chain validator to report by rule.
* The ``mode=`` tables answered only to themselves. Both are now bound to the
  product's own tuples (``TortoiseSDK.SEARCH_KNOWLEDGE_MODES`` and
  ``mcp_server._RECALL_MODES``), the same bind the ``section=`` table already had,
  so a mode the product adds reds this file instead of going unmeasured.
* The documented ambient flake was mitigated for ONE tool while every arm was
  exposed to it. The transport wait bound is now widened once, in the fixture, for
  every arm; the ``sources_state`` projection stub stays for what it actually is —
  that tool's own control-plane dependency.

A THIRD REVIEW ROUND (r8) — what it changed
===========================================

Two findings, both *claim vs assertion* rather than product defects, both fixed by
making the fixture and the assertion measure the same thing:

* ``test_review_link_candidates_answers_both_directions`` asserted that the
  operator's TARGET was proposed — but the seed CONNECTS that pair, and
  ``sdk._review_add`` skips connected pairs, so the row's verdict came from an
  unengineered pair clearing the 0.72 similarity band. Measured consequence: the
  same test code red on a box without the embeddings extra and green on one with
  it (the TF-IDF fallback scores a template-sharing pair far below 0.72). The
  seed now carries an engineered pair — verbatim wording that scores 1.000 under
  BOTH the embedding cosine and the TF-IDF fallback — and the row asserts both
  halves: that pair IS proposed, and the above-band pair joined by the seeded
  IMPL operator is NOT (which is what makes the ``connected`` skip falsifiable).
* ``_PlainText`` was a guard with no reddening row: ``_text_of`` renders a dict
  too, so reverting the sentinel to the pre-r6 ``{"_text": …}`` left the file
  green. Both ``deletion`` token refusals now assert the WIRE SHAPE
  (``isinstance(out, str) and not isinstance(out, dict)``), which reds on exactly
  that revert.
"""

from __future__ import annotations

import os

# 67: TORTOISE_SECRET_PEPPER is mandatory for auth module import.
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import json
import re
from pathlib import Path

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.tool_registry import TOOL_REGISTRY

# ── the live surface, as the registry declares it ───────────────────────────

LIVE_TOOLS = frozenset(t.name for t in TOOL_REGISTRY)

#: Live tools that **cannot** be driven through the authenticated transport.
#: Every entry names the mechanism, because "could not drive it" is a finding
#: only when it says why. None of these is a pass.
UNDRIVEN: dict[str, str] = {
    # ⛔ `tortoise_org_create` LEFT THIS MAP IN #11609 LANE P12, with the door itself:
    # it was the one `UNDRIVEN` row whose "excluded from tenant HTTP by design" reason
    # described a door that had NO tenant caller to exclude — it answered stdio only.
    # Tenancy is not on the MCP (settled 2026-09-22), so the row is now DRIVEN where the
    # operation actually lives: `test_tenancy_is_driven_through_the_sdk_block_not_an_mcp_door`
    # provisions a graph through the approved SDK method (`create_memory_graph`, row 29).
    "tortoise_index_sources_from_directory":
        "UNDRIVEN — excluded from tenant HTTP by design: the directory argument is "
        "a caller-controlled filesystem walk on the HOST, a vector the tenant door "
        "must not expose.",
    "tortoise_mine_knowledge_from_directory":
        "UNDRIVEN — excluded from tenant HTTP by design: same HOST filesystem walk "
        "as index_sources_from_directory.",
    "tortoise_refresh_confidence":
        "UNDRIVEN — excluded from tenant HTTP by design: the 4-tool refresh family "
        "is served by the hosted REST API / stdio lane, not the tenant MCP door.",
}

#: The arguments each `UNDRIVEN` tool is PROBED with, so "it cannot be driven
#: here" is MEASURED per tool rather than asserted from the registry row (#13886
#: r6, F1). Each probe is a VALID request for its tool, so the only thing that
#: can refuse it is the transport guard this file credits with the refusal — a
#: malformed probe would "refuse" for the wrong reason and prove nothing.
_UNDRIVEN_PROBE_ARGS: dict[str, dict] = {
    "tortoise_index_sources_from_directory": {"directory": "/tmp"},
    "tortoise_mine_knowledge_from_directory": {"directory": "/tmp"},
    "tortoise_refresh_confidence": {},
}

#: Per-ARM gaps inside a tool that is otherwise driven. A tool can be DRIVEN and
#: still have an arm this lane cannot reach; saying so is the difference between
#: a measured gap and a silent claim. These are NOT passes either.
ARM_GAPS: dict[str, str] = {
    "tortoise_approve_merge(data)":
        "ARM GAP — the merge SUCCESS arm is unreachable here: `create_object` "
        "deduplicates on `canonical_name`, so seeding two identical names returns "
        "the SAME id and no ambiguity pair exists (measured: 'has no ambiguity "
        "pair on the current graph'). The refusal arm IS driven.",
    "tortoise_manage_sources(enable)":
        "ARM GAP — the `enable` arm requires a connected GitHub account and refuses "
        "by naming that (`GitHub not connected`). The `list` and `disable` arms are "
        "driven, and `disable` is read back through `list`.",
}

#: Live tools whose DECLARED `http_policy` and OBSERVED tenant-HTTP behaviour
#: disagree on this head. Recorded so the disagreement is visible at the row that
#: would otherwise absorb it as a pass (#13886 review, finding 11). The registry
#: row is the product's declaration and this file does not edit it.
HTTP_POLICY_DISAGREEMENTS: dict[str, str] = {
    "tortoise_expand_relationships":
        "Declared `http_policy=False` (not on the tenant HTTP surface) yet its "
        "handler carries NO first-statement transport guard, so it ANSWERS over "
        "HTTP with a real payload. Tracked in #13170 (opened 2026-11-17, before "
        "this row; this suite is independent confirmation and adds no peer issue). "
        "The case below drives it and asserts the payload, because the behaviour "
        "is real whichever way the registry row is settled.",
}


# ── transport helpers (the fixture shape from tests/test_mcp_http.py) ───────

def _parse_sse_json(r):
    """Parse a body that may be SSE-framed (event: message data: {...}).

    A tool may emit MCP notifications (e.g. tools/list_changed from deferred
    toolset discovery) before its JSON-RPC response; return the response event.
    """
    text = r.text
    if text.startswith("event:") or "\ndata: " in text:
        msgs = []
        for line in text.splitlines():
            if line.startswith("data: "):
                import json
                try:
                    msgs.append(json.loads(line[len("data: "):]))
                except ValueError:
                    continue
        for msg in reversed(msgs):
            if isinstance(msg, dict) and ("id" in msg or "result" in msg or "error" in msg):
                return msg
        return msgs[-1] if msgs else None
    return r.json()


class _NoPayload:
    """An answer that carried no payload at all: no content block, no
    ``structuredContent``, and ``isError`` false.

    ⛔ It is deliberately NEITHER a ``list`` NOR a ``dict``. The pre-r6 helper
    returned ``[]`` for this case, which made the *broken seam* answer identical
    to the *empty-but-correct collection* the arms assert — the helper created
    the collision its own docstring said it prevented (`#13886` r6, F2). A
    sentinel that satisfies no collection assertion cannot do that.

    ``result`` is kept so an arm can assert the WIRE shape it observed
    (``isError is False``) instead of asserting the helper's opinion of it.

    The spec is why NO wire reading can do better: ``CallToolResult.content`` is a
    required ``ContentBlock[]``, ``structuredContent`` is OPTIONAL, and a
    successful empty result may legitimately use an empty ``content`` array
    (MCP schema, ``tools/call``). So "empty payload" and "no payload" are the same
    wire shape — the arms that care are driven against SEEDED content, and the
    two that genuinely answer nothing assert this sentinel.
    """

    __slots__ = ("result",)

    def __init__(self, result):
        self.result = result

    def __repr__(self):
        return f"<_NoPayload isError={self.result.get('isError')!r}>"


class _PlainText(str):
    """A NON-JSON tool answer — the handler returned a bare string, so FastMCP
    serves it as ``content[0].text`` verbatim (a refusal's wording, e.g.
    ``deletion``'s token errors).

    A ``str`` SUBCLASS on purpose: the pre-r6 helper returned
    ``{"_text": text}``, and that dict satisfied ``isinstance(out, dict)`` plus
    ``"error" not in out`` — so a *text* refusal could pass a *structured-payload*
    arm (`#13886` r6, F2). A string can satisfy neither.

    ⛔ The guard is only guard-shaped if a revert REDS something. The two
    ``deletion`` token arms assert ``isinstance(out, str) and not
    isinstance(out, dict)``, because ``_text_of`` renders both forms and would
    otherwise pass on the dict this subclass exists to prevent (`#13886` r8, F2).
    """


def _text_of(out):
    """The refusal WORDING of a non-JSON answer, or the JSON rendering of a
    structured one — what the two `deletion` token cases read.

    ⛔ The two renderings are NOT interchangeable, and this helper must never be
    used to tell them apart: it renders a dict as well as a str, so a text
    refusal that regressed to ``{"_text": …}`` still "contains" its wording.
    The two token cases therefore ALSO assert the wire shape
    (``isinstance(out, str) and not isinstance(out, dict)``) — that is the half
    that reds on the regression (`#13886` r8, F2).
    """
    if isinstance(out, str):
        return str(out)
    return json.dumps(out, default=str)


def _tool_payload(body):
    """The PAYLOAD is ``content[0]``; later blocks are appended disclosures.

    Same rule as ``tests/test_mcp_http.py::_tool_result``: joining every block
    turns a write into ``{"text": …}`` once a disclosure block appears (#10084).

    An EMPTY collection is served EITHER as ``content: [{"text": "[]"}]`` or as
    ``content: []`` with the value carrying in ``structuredContent.result`` —
    BOTH measured on this surface (``graph_overview(section='tags')`` takes the
    first shape, ``check_structure`` the second). A response that carries NEITHER
    (measured: ``get_entity(type='governance')`` over a Point that owns nothing,
    and ``list_knowledge(kind='batch')`` against an unseeded batch set) is
    ``_NoPayload``, NOT ``[]`` — see the sentinel. Those two arms are driven
    against SEEDED content instead, so neither has to tell an empty answer from
    a missing one.
    """
    result = (body or {}).get("result", {}) or {}
    if isinstance(result, dict) and "content" in result:
        blocks = [c for c in result["content"] if isinstance(c, dict)]
        text = blocks[0].get("text", "") if blocks else ""
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return _PlainText(text)
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and "result" in structured:
            return structured["result"]
        # Zero content blocks and no structuredContent: the answer carried no
        # payload. Say THAT (see `_NoPayload`) rather than manufacturing the
        # empty collection an empty-value arm wants to see.
        if not blocks and not result.get("isError"):
            return _NoPayload(result)
    return result


class _Door:
    """Authenticated MCP transport with a counter for JSON-RPC ids."""

    def __init__(self, tc):
        self._tc = tc
        self._n = 0

    def call(self, name, arguments=None):
        self._n += 1
        r = self._tc.post("/mcp", json={
            "jsonrpc": "2.0", "id": self._n, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        })
        return r.status_code, _tool_payload(_parse_sse_json(r))


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """One embedded store, seeded with the minimum real content every read needs.

    The team graph is ``namespace=<org_id>`` (``mcp_auth._get_org_sdk``), which is
    why the seeder opens that namespace on the same db file the request-scoped SDK
    will open. Embedded (no Docker) mirrors the ``test_mcp_http.py`` fixture.
    """
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise import mcp_auth as _mcp_auth
    from tortoise.mcp_server import create_http_app

    # ── the ambient red this row must not inherit (#13886 r6, F6) ───────────
    # ``mcp_server._await_under_mcp_wait_bound`` spends
    # ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10 s — a MODULE CONSTANT with no env
    # knob ON PURPOSE, ``mcp_auth.py:792``: once a caller codes to the number a
    # silent env change is a client-visible contract change). This fixture
    # provisions an org, mints a key and makes a dozen transport calls PER TEST,
    # so on a contended box a dispatch can breach the bound, and the refusal then
    # describes the ENVIRONMENT rather than the payload this row exists to assert.
    # MEASURED as a red in a full-file run of this module:
    #
    #     transport wait bound (10s) exceeded: MCP tools/call tortoise_manage_sources
    #
    # A payload row that reds on ambient load pins nothing, so the bound is
    # widened FOR THIS MODULE's tests only. Both seams read the constant at CALL
    # time (``mcp_server.py:1680``/``:2994``), so a scoped attribute patch reaches
    # them, and every clamp derived from it only ever REDUCES. ⛔ This is the
    # UNIFORM half of the mitigation — it covers every arm, which is what the r6
    # review found missing when the only mitigation was the one tool-specific
    # projection stub below.
    monkeypatch.setattr(_mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 60.0)

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    db = str(tmp_path / "capstone.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db)

    reg = TortoiseSDK(db_path=db, namespace="registry")
    team = reg._org_create("capstone-v2-team")
    key = reg._apikey_create(team["id"], "capstone")["api_key"]
    org = team["id"]

    sdk = TortoiseSDK(db_path=db, namespace=org)
    s: dict[str, str] = {}
    s["org"] = org

    # ── the seed ────────────────────────────────────────────────────────────
    # ⛔ ``dedup=False`` ON THE TWIN POINTS BELOW: this seed deliberately holds
    # rows that differ ONLY in what the fixture wires around them (an operator
    # into a verbatim twin, a superseded twin beside a live one), so a write-door
    # fold would merge the pair the fixture exists to contrast. Since #15700
    # ``create_point`` folds identical content by default; every assertion in this
    # module and in `tests/test_mcp_surface_eval.py` is unchanged.
    s["claim"] = sdk._create_point(
        "statement", "The capstone V2 lane proves payloads, not statuses.",
        dedup=False)["id"]
    # A CALIBRATED claim: the `check_confidence(claim_id=…)` happy path refuses
    # an uncalibrated evidence point by name, so the happy path needs one that
    # carries a credibility prior.
    s["calibrated"] = sdk._create_point(
        "statement", "A calibrated seeded claim for the confidence arm.",
        credibility="high")["id"]
    # ⛔ The operator's TARGET restates the SOURCE verbatim ON PURPOSE.
    # `review_link_candidates(mode='add')` skips pairs that already share a
    # connection (`sdk._review_add`: `if frozenset((a, b)) in connected:
    # continue`), so a connected pair can only make that skip FALSIFIABLE if
    # its similarity clears the 0.72 band — otherwise "not proposed" is
    # indistinguishable from "scored too low" and deleting the skip reds
    # nothing (`#13886` r8, F1). Verbatim wording scores 1.000 under BOTH
    # scorers (bge-small cosine, and the TF-IDF fallback `_encode` degrades to
    # when the embeddings extra is absent — #399), so no box can change the
    # verdict.
    s["claim2"] = sdk._create_point(
        "statement", "The capstone V2 lane proves payloads, not statuses.",
        dedup=False)["id"]
    # ── the `check_confidence(topic=…)` seed ───────────────────────────────
    # That arm dispatches to `belief_timeline`, which RESOLVES the topic as an
    # ENTITY and returns the CONCLUDED DECISION EVENTS `aboutObject`-linked to it
    # (#15147 S7 — it used to return `decision` Points, and a decision Point is
    # the retired shape, #14910). A node carrying a `topic=` PROPERTY is a
    # different shape altogether: it is not an Object and owns no edge, so that
    # seed answers `[]` STRUCTURALLY. The earlier draft seeded the property and
    # recorded the empty answer as a measured "arm gap", i.e. it read as "this
    # tool is broken" when it was the seed. The seed is therefore a decision
    # Event that the served contract admits on all three counts it filters on:
    # `eventKind` names a decision, `endedAt` is set and an `outcome` is chosen
    # (§1 — a `live` row with an `endedAt` is CONCLUDED).
    s["topic"] = "capstone-topic"
    s["topic_object"] = sdk._create_object(
        "capstone-topic", objectKind="core:thing")["id"]
    s["topic_decision"] = sdk.create_entity(
        "event", "The capstone retrieval window ships in Q3.",
        eventKind="decision", status="live",
        startedAt="2026-12-01T00:00:00Z", endedAt="2026-12-04T00:00:00Z",
        aboutObject="capstone-topic")["node"]["id"]
    # ⛔ A concluded decision's selection is a `selectedIn` edge (#15195), not the
    # retired `outcome` field — `belief_timeline`'s population is CONCLUDED
    # decisions, so the seed needs the edge or the chain is legitimately empty.
    sdk._create_edge(
        "selectedIn",
        sdk._create_object("Q3 window option",
                           objectKind="WorkItem", status="live")["id"],
        s["topic_decision"])
    # ── the `rank_options` seed (#15147 S9) ───────────────────────────────
    # That arm ranks ONE decision's options, so the seed is a decision with a
    # real menu and a chosen outcome: `write_question` is the writer that mints
    # the concluded Event, one draft `WorkItem` per option and the
    # `consideredIn` participation edges (its own case above asserts that reply).
    # ⛔ NO evidence statement: `write_question` hangs each statement off the
    # CHOSEN option with an IMPL operator, and this shared seed is also what
    # `graph_overview(section='structure')` counts (`operators == 1` is asserted
    # there, and it is the seeded operator that assertion names). The numbers
    # this arm serves are asserted in `tests/test_15147_surface.py`, which owns a
    # seed carrying the evidence.
    _ranked = sdk._write_question(
        ["Capstone option A", "Capstone option B"], [], 0)
    s["rank_decision"] = _ranked["decision_id"]
    s["rank_options"] = _ranked["option_ids"]
    s["object"] = sdk._create_object("Widget", objectKind="core:thing")["id"]
    s["subject"] = sdk._create_subject("Alice")["id"]
    # ⛔ #15735 — TWO values, because they are two different things now: `id` is
    # the node's immutable canonical identity, `url` is the mutable LOOKUP
    # property. Every source door on this surface takes a `url` (a caller names a
    # source the way it always has), so the arms below address `source` (the url)
    # — `id == url` was the pre-slice-2 coincidence that let one value stand for
    # both. `source_id` is the canonical id, for the assertions that name an
    # identity.
    _src = sdk.register_source("https://example.test/a", "web")
    s["source"] = _src["url"]
    s["source_id"] = _src["id"]
    s["event"] = sdk._create_event("Deploy", eventKind="core:action")["id"]
    s["operator"] = sdk._create_operator("IMPL", s["claim"], [s["claim2"]])["id"]
    # ── the `review_link_candidates` seed ─────────────────────────────────
    # A related-but-UNCONNECTED pair the add arm must PROPOSE. The pre-r8 row
    # asserted `claim2` — the operator's target — so the pair it named is
    # excluded BY CONSTRUCTION and its pass rested on some other pair clearing
    # 0.72 incidentally, i.e. on the box having the embedding model (measured:
    # the same test code, `1 failed, 122 passed` on one box and `123 passed` on
    # another at a docstring-only head — `#13886` r7 ISSUE 2 / r8 F1). This
    # pair is engineered instead: verbatim wording ⇒ similarity 1.000 under
    # the embedding cosine AND under the TF-IDF fallback, and no edge between
    # the two, so "proposed" is the product's answer on every box.
    s["review_pair"] = [
        sdk._create_point(
            "statement",
            "A related-pair statement seeded for the link-candidate arm.",
            # ⛔ TWO points with VERBATIM-identical content is this pair's entire
            # premise ("it must PROPOSE the unconnected verbatim pair, and must
            # SKIP the connected one"), and since #15700 ``create_point`` folds
            # identical content by default — so the pair became ONE point and the
            # queue came back empty (`add.0` → IndexError). Assertions unchanged.
            dedup=False,
        )["id"]
        for _ in range(2)
    ]
    s["session"] = "sess-capstone-1"
    sdk._create_event("capstone session", eventKind="AgentSession",
                     session_id=s["session"], agent_name="capstone")

    # ── the `structure_check` seed ────────────────────────────────────────
    # `check_structure` runs the product-strategy chain validators, and against
    # a graph holding no chain kinds its CORRECT report is `[]` — so the arm was
    # proven only to answer a list (`#13886` r6, F3). One live `useCase` with no
    # parent JTBD is exactly the shape the `orphan_use_case` rule reports, which
    # is what lets the assertion below read a VIOLATION back out instead of
    # asserting an empty answer.
    s["use_case"] = sdk._create_point(
        "useCase",
        "An orphaned capstone useCase, seeded so the chain validator has "
        "something to report.")["id"]

    # ── the `batch` seed ──────────────────────────────────────────────────
    # `list_knowledge(kind='batch')` and `list_batches` against an UNSEEDED
    # batch set carry no payload at all over this transport (measured), which is
    # the same wire shape as a broken seam. A real ingest gives both arms an id
    # to read back, so neither assertion has to accept an empty answer.
    s["batch"] = sdk._ingest({
        "points": [{"content": "An ingested capstone batch point.",
                     "kind": "statement"}],
    })["batch_id"]

    # ── transport ───────────────────────────────────────────────────────────
    app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                          _registry_sdk=reg)

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with app.lifespan(app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=app)])
    tc = TestClient(parent)
    tc.headers.update({
        "Authorization": f"Bearer {key}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    })
    with tc:
        yield _Door(tc), s, sdk


@pytest.fixture
def sources_state(monkeypatch):
    """The onboarding projection the two ``manage_sources`` arms read, INJECTED.

    Same seam, and the same reason, as ``tests/test_mcp_http.py``'s
    ``test_gate_cache_no_refetch_within_ttl``: the real projection's graph leg
    reports ``unavailable`` when the embedded store is contended, and under a
    loaded box the dispatch can breach the 10 s transport wait bound — MEASURED
    on this row, one red in a full-file run of this module:

        transport wait bound (10s) exceeded: MCP tools/call tortoise_manage_sources

    That refusal is produced by the ENVIRONMENT, so it says nothing about the
    payload this row exists to assert — and it reds a file every PR inherits.

    The WRITER is stubbed onto the SAME dict rather than the read alone, so the
    ``disable`` -> ``list`` round trip below stays a real round trip through the
    tool's own write and the tool's own projection. What is removed is the
    ambient dependency (the registry probe's latency), not the assertion.

    ⛔ This is NOT the ambient-flake mitigation any more (`#13886` r6, F6): it is
    specific to ``manage_sources``'s own control-plane read, and it left every
    other graph-reading arm exposed to the transport wait bound. That red is now
    handled once, for every arm, by the `seeded` fixture — see the bound patch
    there. Keeping the two separate is the point: this stub is about the tool's
    dependency, the fixture patch is about the ENVIRONMENT.
    """
    from tortoise import hosted_api

    state: dict[str, object] = {}
    writes: list[dict[str, object]] = []

    def _projection(_org_id):
        return state

    def _write(_org_id, _echo=True, **fields):
        writes.append(dict(fields))
        state.update(fields)
        return state

    monkeypatch.setattr(hosted_api, "_get_onboarding_projection", _projection)
    monkeypatch.setattr(hosted_api, "_update_onboarding_state", _write)
    return state, writes


def _ids(rows):
    """Every id-shaped field in a collection, for containment assertions."""


    out = set()
    for row in rows or []:
        if isinstance(row, dict):
            for k in ("id", "eventId", "url", "canonicalUrl"):
                if isinstance(row.get(k), str):
                    out.add(row[k])
    return out


# ══════════════════════════════════════════════════════════════════════════
# 0 — the accounting gate: no live tool escapes this row unnoticed
# ══════════════════════════════════════════════════════════════════════════

def test_every_live_tool_is_accounted_for():
    """Every live tool is either DRIVEN below or recorded UNDRIVEN with a reason.

    This is the row's anti-silence gate. Adding a tool to the registry without a
    payload case fails here, so the surface cannot grow past V2 unnoticed — the
    failure names the new tool.

    It does NOT prove the driven tools' payloads; the per-tool tests do that.
    """
    driven = _driven_tool_names()
    recorded = driven | set(UNDRIVEN)
    missing = LIVE_TOOLS - recorded
    assert not missing, (
        "live tool(s) with no V2 payload case and no recorded reason: "
        f"{sorted(missing)} — add a case, or record UNDRIVEN with the mechanism")
    # ⛔ RETIRED NAMES ARE ACCOUNTED FOR, not tolerated (#11609 lane P11). Nine doors
    # retired FORWARD in that lane (`search`, `search_sessions`, `suggest_entry_points`,
    # `list_batches`, `list_namespaces`, `diary_read`, `expand_relationships`,
    # `check_structure`, `calibrate_summary`) and this file still DRIVES them, because the
    # #3883 shim serves a retired name and its reply is exactly what a caller migrating off
    # it receives — dropping those cases would delete the evidence that the shim answers.
    # So they are subtracted BY NAME rather than allowed through: a name that is neither
    # live nor on this list still reds, which is the property this gate is for.
    unknown = recorded - LIVE_TOOLS - set(RETIRED_DRIVEN)
    assert not unknown, (
        "this file names tool(s) that are not live (retired or never existed): "
        f"{sorted(unknown)} — a case for a retired name belongs to row V3")
    stale_retired = set(RETIRED_DRIVEN) - recorded
    assert not stale_retired, (
        f"RETIRED_DRIVEN names tool(s) this file never drives: {sorted(stale_retired)} — "
        "the list must describe the cases that exist")


def test_the_declared_coverage_matches_the_tools_this_file_ACTUALLY_CALLS():
    """`_DRIVEN_BY_TEST` must equal the set of tools passed to ``door.call(...)``.

    Without this, the accounting gate above is only as honest as a hand-typed
    tuple: delete a test (or gut it) and the tuple keeps claiming coverage
    forever. That is the same silent-drift class the file exists to catch, so it
    is read off the AST rather than trusted.
    """
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(__file__).read_text())
    called = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "call"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            called.add(node.args[0].value)

    declared = set(_DRIVEN_BY_TEST)
    assert not declared - called, (
        "declared as driven but NEVER called by any test (the list has drifted): "
        f"{sorted(declared - called)}")
    assert not called - declared - set(UNDRIVEN), (
        "called by a test but not declared in _DRIVEN_BY_TEST: "
        f"{sorted(called - declared - set(UNDRIVEN))}")


def test_undriven_entries_name_a_mechanism():
    """`UNDRIVEN` is a finding only when it says why — never a bare label."""
    for name, reason in UNDRIVEN.items():
        assert reason.startswith("UNDRIVEN — "), name
        assert len(reason) > 60, f"{name}: reason must name the mechanism"
    # …and every entry must carry a probe, or its refusal is never measured
    # (`#13886` r6, F1): a new UNDRIVEN entry with no probe would otherwise be
    # the pre-r6 state again — prose, with nothing driving it.
    assert set(_UNDRIVEN_PROBE_ARGS) == set(UNDRIVEN), (
        "UNDRIVEN entries and probe arguments disagree — every entry needs a "
        f"probe: {sorted(set(UNDRIVEN) ^ set(_UNDRIVEN_PROBE_ARGS))}")


def test_tenancy_is_driven_through_the_sdk_block_not_an_mcp_door(tmp_path, monkeypatch):
    """`tortoise_org_create`'s replacement is DRIVEN here, not asserted by name.

    ⛔ WHY THIS TEST EXISTS. #11609 lane P12 archived the `tortoise_org_create` door:
    account tenancy is not on the MCP (settled 2026-09-22) and the door was excluded
    from tenant HTTP, so its only caller was stdio. The risk a retirement carries is
    that the capability quietly stops existing, so the SDK/REST equivalent that
    replaces it is DRIVEN in this file rather than credited by a comment:

      · the approved SDK tenancy method (`create_memory_graph`, row 29) actually
        provisions a graph and answers a graph id/namespace — the same operation the
        archived door performed;
      · the tenant MCP surface no longer advertises the door.

    ⛔ It is provisioned on the EMBEDDED fixture (no Supabase), because the assertion
    is about the METHOD answering, not about a control-plane backend.
    """
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    db = str(tmp_path / "tenancy.db")
    reg = TortoiseSDK(db_path=db, namespace="registry")
    team = reg._org_create("capstone-p12-tenancy")
    sdk = TortoiseSDK(db_path=db, namespace=team["id"])

    created = sdk.create_memory_graph(team["id"], "capstone-p12-graph")
    assert created.get("graph_id"), f"create_memory_graph answered no graph id: {created}"
    assert created.get("name") == "capstone-p12-graph", created
    # …and the MCP door it replaces is GONE from the advertised surface.
    assert "tortoise_org_create" not in LIVE_TOOLS, (
        "the tenancy door is advertised again — reopening a recorded ruling (#11609 "
        "settled 2026-09-22: tenancy is not on the MCP), not fixing a defect")


def test_every_http_excluded_tool_is_accounted_for():
    """A tool declared OFF the tenant HTTP surface must be either UNDRIVEN or a
    recorded disagreement — so a new `http_policy=False` row cannot appear and be
    silently exercised (or silently skipped) here.

    This is the registry-to-file binding: the reviewer's finding was that
    `_DRIVEN_BY_TEST` is hand-typed prose. Binding it to `http_policy` makes the
    registry itself the authority for which tools the transport may serve.

    ⛔ BOTH DIRECTIONS (`#13886` r6, F1). The pre-r6 test only asserted
    `declared_excluded − UNDRIVEN − DISAGREEMENTS == ∅` and
    `driven_excluded ⊆ DISAGREEMENTS`, so an `UNDRIVEN` tool whose row flipped to
    `http_policy=True` stayed green: it was servable over HTTP and still read as
    "cannot be driven here". The subset below is that missing direction.
    """
    declared_excluded = {t.name for t in TOOL_REGISTRY if not t.http_policy}
    unrecorded = declared_excluded - set(UNDRIVEN) - set(HTTP_POLICY_DISAGREEMENTS)
    assert not unrecorded, (
        "http_policy=False tool(s) with neither an UNDRIVEN entry nor a recorded "
        f"HTTP_POLICY_DISAGREEMENT: {sorted(unrecorded)}")
    # an exclusion we DID drive must be declared as a disagreement, not left
    # looking like an ordinary drivable tool
    driven_excluded = declared_excluded & set(_DRIVEN_BY_TEST)
    assert driven_excluded <= set(HTTP_POLICY_DISAGREEMENTS), (
        "tool(s) driven over HTTP while the registry declares http_policy=False, "
        f"with no recorded disagreement: {sorted(driven_excluded)}")
    # …and the OTHER direction: every UNDRIVEN tool must actually BE declared
    # off the tenant HTTP surface. Without this, flipping one row to
    # `http_policy=True` leaves the tool servable AND unmeasured.
    assert set(UNDRIVEN) <= declared_excluded, (
        "UNDRIVEN tool(s) the registry declares SERVABLE over tenant HTTP — the "
        "entry is stale: either drive it (and drop the entry) or fix the "
        f"http_policy row: {sorted(set(UNDRIVEN) - declared_excluded)}")


@pytest.mark.parametrize("name", sorted(_UNDRIVEN_PROBE_ARGS))
def test_every_undriven_tool_is_REFUSED_by_the_tenant_door(seeded, name):
    """Each `UNDRIVEN` entry is DRIVEN once, expecting the transport refusal.

    This is the half the file already applied to the `dream_health` section gap
    (`test_the_dream_health_gap_is_the_measured_refusal`): "could not drive it"
    is a claim about the TRANSPORT, and a claim is measured, not asserted from a
    registry row. Without it, dropping a handler's `_http_excluded_error()`
    guard makes the tool answer a real (and unasserted) payload over HTTP while
    every accounting test above stays green — the silent un-coverage these rows
    exist to prevent (`#13886` r6, F1).

    The refusal is asserted by CODE (`-32004`) and by its wording, not by
    "an error came back": a different refusal would mean the tool refused for a
    reason this entry does not name."""
    door, _s, _ = seeded
    status, out = door.call(name, _UNDRIVEN_PROBE_ARGS[name])
    assert status == 200
    text = json.dumps(out, default=str)
    assert "-32004" in text, (
        f"{name} is recorded UNDRIVEN but the tenant door did not answer the "
        f"HTTP-exclusion refusal: {out!r}")
    assert "not available over HTTP" in text, out


def test_recorded_disagreements_explain_themselves():
    for name, reason in HTTP_POLICY_DISAGREEMENTS.items():
        assert len(reason) > 80, f"{name}: disagreement must name the mechanism"
    for name, reason in ARM_GAPS.items():
        assert reason.startswith("ARM GAP — "), name
        assert len(reason) > 80, f"{name}: arm gap must name the mechanism"


def _driven_tool_names():
    """The tools this file calls over the transport, read off its case list."""
    return set(_DRIVEN_BY_TEST)


#: Tools driven by the per-family tests in this file. Listed here so the
#: accounting gate can assert coverage without importing pytest's collection —
#: the alternative (trusting the tests to remember) is what lets a new tool slip
#: past a row unnoticed.
#: ⛔ The retired-forward doors (#11609 lane P11) stay in this list ON PURPOSE: the
#: #3883 shim answers them, so driving them measures what a migrating caller actually
#: receives. `RETIRED_DRIVEN` below is what keeps the coverage gate honest about which
#: of these names are no longer advertised.
RETIRED_DRIVEN = (
    "tortoise_search", "tortoise_search_sessions", "tortoise_suggest_entry_points",
    "tortoise_list_batches", "tortoise_list_namespaces", "tortoise_diary_read",
    "tortoise_expand_relationships", "tortoise_check_structure",
    "tortoise_calibrate_summary",
)

_DRIVEN_BY_TEST = (
    "tortoise_list_knowledge", "tortoise_search_knowledge", "tortoise_search",
    # ⛔ #11609 lane P12 ARCHIVED `tortoise_query`; its read is driven through
    # `tortoise_search_knowledge(mode="full_text")` (already listed above), which is the
    # arm the door's two retired pointers name.
    "tortoise_get_entity", "tortoise_create_entity",
    "tortoise_graph_overview", "tortoise_check_confidence",
    "tortoise_rank_options",
    "tortoise_calibrate_summary", "tortoise_check_connection",
    "tortoise_check_structure", "tortoise_explore_connections",
    "tortoise_expand_relationships", "tortoise_review_link_candidates",
    "tortoise_list_batches", "tortoise_list_namespaces",
    "tortoise_manage_source_trust", "tortoise_register_source",
    "tortoise_poll_events", "tortoise_diary_read", "tortoise_search_sessions",
    "tortoise_suggest_entry_points", "tortoise_write_question",
    "tortoise_record_decision", "tortoise_link_entities",
    "tortoise_adjust_relationship",
    # ⛔ `tortoise_ingest` LEFT THIS TUPLE WITH ITS DOOR (#14919 / #15164 / #15367): the
    # name was ARCHIVED, not retired forward, so no #3883 shim answers it and it is
    # neither live nor in `RETIRED_DRIVEN` — driving it here reddened the accounting
    # gate below on a name that has no door to drive. It is NOT an `UNDRIVEN` entry
    # either: `UNDRIVEN` is for a tool the registry STILL DECLARES and tenant HTTP
    # still EXCLUDES — the gate asserts `set(UNDRIVEN) <= declared_excluded` and then
    # PROBES each entry for the tenant door's refusal — so an archived name would fail
    # both (no registry row to exclude, no door to refuse). (`RETIRED_DRIVEN` is the
    # third list, for names the #3883 shim still ANSWERS; this door answers a plain-text
    # refusal, so it is in neither.)
    #
    # The replacement is measured in TWO places, because the deleted case asserted two
    # different things: `tests/test_11609_door_retirement.py`
    # (`TestTheDroppedDoorsDestinationIsMeasured` — the REST route exists, calls the
    # approved `write_knowledge_batch`, resolves the tenant from the target), and
    # `tests/test_14919_rest_ingest.py::test_the_route_writes_the_same_bundle_the_door_did`
    # — which now also reads the created point back by the id the receipt named, the
    # write→readback identity this file cannot assert without the door.
    "tortoise_approve_merge", "tortoise_update_knowledge",
    "tortoise_supersede_knowledge", "tortoise_delete_knowledge",
    "tortoise_get_historical_knowledge",
    "tortoise_graph_set_recording", "tortoise_manage_sources",
    "tortoise_ingest_knowledge",
    # #15195's 28th door (#15540). Driven for a PAYLOAD, not a status:
    # `TestWritesAreReadableBack::test_the_choices_door_writes_a_set_the_choices_read_lists_back`
    # arms a journal for itself, drives the write, and reads the set back through
    # `graph_overview(section='choices')` (#15571).
    "tortoise_choices",
)


# ══════════════════════════════════════════════════════════════════════════
# 1 — GET returns the seeded node
# ══════════════════════════════════════════════════════════════════════════

class TestGetReturnsSeededNode:
    """`get_entity`'s 7 `type=` arms each return the node that was seeded."""

    @pytest.mark.parametrize("type_,key,field,expected", [
        ("point", "claim", "id", "claim"),
        ("operator", "operator", "id", "operator"),
        ("entity", "object", "id", "object"),
        ("event", "event", "id", "event"),
        ("session", "session", "session_id", "session"),
    ])
    def test_each_type_arm_returns_the_seeded_node(self, seeded, type_, key,
                                                   field, expected):
        door, s, _ = seeded
        status, out = door.call("tortoise_get_entity",
                                {"id": s[key], "type": type_})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get(field) == s[expected], (
            f"get_entity(type={type_!r}) did not return the seeded node: {out}")

    def test_the_events_arm_lists_seeded_events(self, seeded):
        """`type='events'` is a LIST surface — it must contain the seeded event."""
        door, s, _ = seeded
        status, out = door.call("tortoise_get_entity", {"type": "events"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["event"] in _ids(out), out

    def test_omitted_type_auto_detects_the_seeded_point(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_get_entity", {"id": s["claim"]})
        assert status == 200
        assert out.get("id") == s["claim"], out
        assert out.get("content", "").startswith("The capstone V2 lane")

    def test_governance_arm_answers_no_payload_for_a_point(self, seeded):
        """`type='governance'` answers the entities a Subject OWNS. The seed's
        claim is a Point owned by nobody, so the arm answers NOTHING — and over
        the wire that is `content: []` with NO `structuredContent` and
        `isError: false` (MEASURED here), a DIFFERENT wire shape from the empty
        COLLECTIONS below (`list_batches` / `check_structure` carry
        `structuredContent.result: []`).

        ⛔ Asserting `out == []` here asserted the transport HELPER's fallback,
        not the tool (`#13886` r6, F2): the fallback returned `[]` for that exact
        shape, so a broken seam read as a correct empty answer. The assertion is
        now the observed wire shape — and it still reds if the arm starts
        answering rows (the payload becomes a real list)."""
        door, s, _ = seeded
        status, out = door.call("tortoise_get_entity",
                                {"id": s["claim"], "type": "governance"})
        assert status == 200
        assert isinstance(out, _NoPayload), (
            "a Point owns no entities, so the governance arm must answer no "
            f"payload; got {out!r}")
        assert out.result.get("isError") is False, out


# ══════════════════════════════════════════════════════════════════════════
# 2 — LIST is non-empty and contains the seed, for EVERY `kind=` arm
# ══════════════════════════════════════════════════════════════════════════

class TestListKnowledgeKinds:
    """`list_knowledge(kind=…)` is proven per KIND, not for `claim` alone.

    Part A of `docs/product/bridge-table.md` records 7 sources absorbed by this
    target with `kind=` as the discriminator. A case that only proves `claim`
    leaves six arms unproven — and they are different queries.
    """

    def test_claim_kind_contains_the_seeded_claim(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_list_knowledge", {"kind": "claim"})
        assert status == 200
        rows = out.get("results") if isinstance(out, dict) else out
        assert s["claim"] in _ids(rows), out

    def test_source_kind_contains_the_seeded_source(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_list_knowledge", {"kind": "source"})
        assert status == 200
        assert isinstance(out, list) and out, out
        urls = {row.get("url") for row in out if isinstance(row, dict)}
        assert s["source"] in urls, out

    def test_source_reliability_kind_reads_the_seeded_source(self, seeded):
        """`kind='source_reliability'` is a PER-SOURCE read: it requires `url=`.

        The URL assertion has no default — a payload MISSING the field must
        fail, which is what `out.get("url", <seed>)` got wrong.
        """
        door, s, _ = seeded
        door.call("tortoise_manage_source_trust",
                  {"url": s["source"], "tier": "high"})
        status, out = door.call("tortoise_list_knowledge",
                                {"kind": "source_reliability",
                                 "url": s["source"]})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("url") == s["source"], out
        # the tier write must have moved it off "untiered"/None
        assert isinstance(out.get("reliability"), (int, float)), out
        assert 0.0 <= float(out["reliability"]) <= 1.0, out
        assert out.get("cache") in {"fresh", "recomputed", "miss"}, out

    def test_batch_kind_reads_the_seeded_batch(self, seeded):
        """`kind='batch'` is a LIST arm. An UNSEEDED batch set renders as
        ``content: []`` with NO ``structuredContent`` (MEASURED), which is the
        same wire shape as a broken seam — so the arm is driven against a real
        seeded batch instead, and the assertion is the batch's own id. Asserting
        "a collection came back" could not tell the two apart (`#13886` r6, F2)."""
        door, s, _ = seeded
        status, out = door.call("tortoise_list_knowledge", {"kind": "batch"})
        assert status == 200
        rows = out.get("results") if isinstance(out, dict) else out
        assert isinstance(rows, (list, tuple)) and rows, out
        assert s["batch"] in {row.get("batch_id") for row in rows
                              if isinstance(row, dict)}, out

    def test_namespace_kind_answers_the_pack_namespaces(self, seeded):
        door, _s, _ = seeded
        status, out = door.call("tortoise_list_knowledge",
                                {"kind": "namespace"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert all(isinstance(r, dict) for r in out), out
        names = {row.get("namespace") for row in out}
        assert names and all(isinstance(n, str) and n for n in names), out

    def test_topic_kind_answers_the_seeded_entitys_profile(self, seeded):
        """`kind='topic'` is a PER-ENTITY read: it must echo the entity it was
        asked about, and report its neighbourhood."""
        door, s, _ = seeded
        status, out = door.call("tortoise_list_knowledge",
                                {"kind": "topic", "entity_id": s["claim"]})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("id") == s["claim"], out
        assert "neighbors" in out, out

    def test_diary_kind_reads_the_seeded_author(self, seeded):
        """`kind='diary'` is PER-AUTHOR. Seed one entry so the arm is not vacuous."""
        door, _s, sdk = seeded
        sdk._create_point("diary", "Seeded diary entry for the read arm.",
                         authoredBy="capstone-author")
        status, out = door.call("tortoise_list_knowledge",
                                {"kind": "diary", "agent": "capstone-author"})
        assert status == 200
        rows = out.get("results") if isinstance(out, dict) else out
        assert isinstance(rows, list) and rows, out
        assert any("Seeded diary entry" in str(row.get("content", ""))
                   for row in rows if isinstance(row, dict)), out


# ══════════════════════════════════════════════════════════════════════════
# 3 — SEARCH returns the seeded claim
# ══════════════════════════════════════════════════════════════════════════

#: The `mode=` table: every value the container dispatches on, with the SHAPE
#: its own arm answers. It is the parametrize TABLE itself, and it answers to the
#: PRODUCT's own tuple (`TortoiseSDK.SEARCH_KNOWLEDGE_MODES`) via
#: `test_the_search_mode_table_is_the_products_mode_set` — the same anti-silence
#: bind the `section=` table carries. Without that bind the table answers only to
#: itself: drop a row, or let the product add a seventh mode, and nothing reds
#: while the file claims "every advertised `mode=` is driven" (`#13886` r6, F5).
_SEARCH_MODE_ASSERTIONS: dict[str, str] = {
    "hybrid": "claim",
    "full_text": "claim",
    "entry_points": "claim",
    "tag": "tag_envelope",
    "sessions": "session",
    "issue_insight": "insight",
}


class TestSearchReturnsSeededClaim:

    def test_the_search_mode_table_is_the_products_mode_set(self):
        """`driven == TortoiseSDK.SEARCH_KNOWLEDGE_MODES`, exactly.

        The table is hand-typed, so without this bind it can silently disagree
        with the product it claims to cover — a new mode would have no case and
        the file would still say "every advertised `mode=` is driven", and a
        deleted row would keep its `_DRIVEN_BY_TEST` credit."""
        assert set(_SEARCH_MODE_ASSERTIONS) == set(
            TortoiseSDK.SEARCH_KNOWLEDGE_MODES), (
            "the search `mode=` table and the product's own mode set disagree: "
            f"{sorted(set(_SEARCH_MODE_ASSERTIONS) ^ set(TortoiseSDK.SEARCH_KNOWLEDGE_MODES))}")

    def test_search_knowledge_hybrid_finds_the_seeded_claim(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_search_knowledge",
                                {"query": "capstone"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["claim"] in _ids(out), out

    @pytest.mark.parametrize("mode,assertion", sorted(_SEARCH_MODE_ASSERTIONS.items()))
    def test_each_search_mode_returns_ITS_OWN_payload(self, seeded, mode,
                                                     assertion):
        """Every advertised `mode=` is driven AND its payload asserted.

        An earlier draft only proved `hybrid` and let the other five pass on
        `out is not None` — which any error dict satisfies. Each arm returns a
        DIFFERENT shape, so each is asserted against its own.

        Each arm also takes a DIFFERENT argument set, and this row used to send
        `query=` to all six. Since #15432 that is REFUSED on the two ENUMERATION
        arms (`full_text`, `tag`), and correctly so: `query` was silently ignored
        there, so the row rested on a call whose question the arm discarded. The
        argument set is read off the product's own :data:`SEARCH_ARM_ARGUMENTS`
        table rather than re-typed here, so a future arm moves this row with it.
        """
        door, s, _ = seeded
        allowed = TortoiseSDK.SEARCH_ARM_ARGUMENTS.get(mode, frozenset())
        args: dict = {"mode": mode}
        if "query" in allowed:
            args["query"] = "capstone"
        if mode == "full_text":
            # Enumeration, not search. `kind=` is the argument this arm DOES
            # forward, so passing it keeps this a POPULATION read of the seeded
            # kind rather than a whole-graph page. It is NOT load-bearing for the
            # assertion below (measured: the row passes without it, the seeded
            # claim being on page 1) — stated so a later reader does not defend a
            # broken row with it.
            args["kind"] = "statement"
        if mode == "tag":
            # No tag is seeded, so this arm's correct answer is the empty
            # ENVELOPE — asserted by its keys and total, not by non-emptiness.
            args["tag"] = "capstone-no-such-tag"
        if mode == "issue_insight":
            # That arm matches a WOULD-BE issue against the graph, and its
            # relevance gate drops a one-token overlap: measured, `query=
            # 'capstone'` alone answers `has_prior: false` with no rows, because
            # the gate needs a measured belief or >= 2 shared tokens. The title
            # below shares three tokens with the seeded claim, which is what puts
            # the seed INSIDE the payload instead of asserting an empty set.
            args["title"] = "capstone V2 lane proves payloads"
        status, out = door.call("tortoise_search_knowledge", args)
        assert status == 200
        assert not (isinstance(out, dict) and "unknown mode" in str(
            out.get("error", "")).lower()), (
            f"mode={mode!r} was refused as unknown: {out}")

        if assertion == "claim":
            rows = out.get("results") if isinstance(out, dict) else out
            assert s["claim"] in _ids(rows), (mode, out)
        elif assertion == "tag_envelope":
            assert isinstance(out, dict), (mode, out)
            assert set(out) >= {"results", "total", "hasMore"}, (mode, out)
            assert out["total"] == 0 and out["results"] == [], (mode, out)
        elif assertion == "session":
            assert isinstance(out, list), (mode, out)
            # the agent session seeded for this fixture must be findable
            assert s["session"] in {r.get("session_id") for r in out
                                     if isinstance(r, dict)}, (mode, out)
        elif assertion == "insight":
            assert isinstance(out, dict), (mode, out)
            assert out.get("has_prior") is True, (
                "the insight arm answered 'no prior work' over a graph that "
                f"carries the seeded claim: {out}")
            points = out.get("data_points")
            assert isinstance(points, list) and points, (mode, out)
            # ⛔ key PRESENCE was the whole assertion before r6 (`#13886` F4,
            # and the same finding in the previous round): `{"has_prior": False,
            # "data_points": []}` satisfied it. The seeded content has to be IN
            # the rows, or the arm is proven to answer, not to answer correctly.
            assert any("capstone V2 lane" in str(dp.get("content") or "")
                       for dp in points if isinstance(dp, dict)), (
                f"the insight rows do not carry the seeded claim: {out}")

    def test_search_finds_the_seeded_claim(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_search", {"query": "capstone"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["claim"] in _ids(out), out

    def test_exact_read_returns_the_seeded_claim(self, seeded):
        """The exact read, driven where it lives after #11609 lane P12.

        ⛔ This case used to call `tortoise_query(kind=...)`, which that lane ARCHIVED. It
        now calls the container arm the door's two retired pointers name —
        `search_knowledge(mode="full_text")` — and the assertion is about the ROWS, not the
        envelope: the `full_text` arm answers a `{results,total,hasMore}` PAGE (a dict),
        so reading `.results` is what makes this case about the seeded claim rather than
        about the shape.
        """
        door, s, _ = seeded
        status, out = door.call("tortoise_search_knowledge",
                                {"mode": "full_text", "kind": "statement"})
        assert status == 200, out
        rows = out.get("results") if isinstance(out, dict) else out
        assert isinstance(rows, list) and rows, out
        assert s["claim"] in _ids(rows), out

    @pytest.mark.parametrize("argument,value", [
        ("min_confidence", 0.5),
        ("order_by", "confidence"),
    ])
    def test_the_exact_read_REFUSES_a_ranking_knob_it_cannot_apply(
            self, seeded, argument, value):
        """#12500, carried to the container by #11609 lane P12.

        `min_confidence`/`order_by` are consumed by the HYBRID arm only: the `full_text`
        and `tag` arms read through the exact accessor (`_paginated_query` /
        `_query_points_by_tag`), which declares neither. Before #12500 a value set on the
        structural path was ACCEPTED and DISCARDED and the unfiltered population served as
        if it had applied — a wrong answer that looked like a right one. The door that
        refused it is archived, so the guard moved into `TortoiseSDK.search_knowledge`,
        and this case drives it through the MCP door a caller actually has.

        The refusal must NAME the knob and the arm that can apply it; a payload carrying
        `results` means the argument was silently dropped again.
        """
        door, _s, _ = seeded
        _status, out = door.call("tortoise_search_knowledge",
                                {"mode": "full_text", "kind": "statement",
                                 argument: value})
        error = str(out.get("error") if isinstance(out, dict) else out)
        assert argument in error, out
        assert "mode='hybrid'" in error or "hybrid" in error, (
            f"the refusal must name the arm that CAN apply it: {out}")
        assert "results" not in (out if isinstance(out, dict) else {}), (
            f"the refused argument was dropped and the read served anyway: {out}")

    def test_suggest_entry_points_returns_the_seeded_claim(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_suggest_entry_points",
                                {"query": "capstone"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["claim"] in _ids(out), out

    def test_search_sessions_returns_the_seeded_session(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_search_sessions", {"query": "capstone"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["session"] in {r.get("session_id") for r in out
                                if isinstance(r, dict)}, out


# ══════════════════════════════════════════════════════════════════════════
# 4 — WRITE returns the created id AND a subsequent read sees it
# ══════════════════════════════════════════════════════════════════════════

class TestWritesAreReadableBack:
    """A write is correct when its id comes back AND the read lane finds it.

    Asserting only the returned id would pass on a handler that creates a node
    nothing can read — the write-shaped version of a status-only assertion.
    """

    @pytest.mark.parametrize("type_,name", [
        ("point", "Capstone point written over the wire."),
        ("object", "Capstone Gadget"),
        ("subject", "Capstone Bob"),
    ])
    def test_entity_write_returns_an_id_the_get_lane_reads_back(
            self, seeded, type_, name):
        door, _s, _ = seeded
        status, out = door.call("tortoise_create_entity",
                                {"type": type_, "name": name})
        assert status == 200
        node = out.get("node", out)
        new_id = node.get("id")
        assert new_id, out

        read_type = "point" if type_ == "point" else "entity"
        status, got = door.call("tortoise_get_entity",
                                {"id": new_id, "type": read_type})
        assert status == 200
        assert got.get("id") == new_id, got

    def test_the_choices_door_writes_a_set_the_choices_read_lists_back(
            self, seeded, tmp_path, monkeypatch):
        """#15195's 28th door: the receipt AND the browse read carry the set.

        #15571 — the surface grew by this door (#15540, owner-approved) and the
        V2 accounting row had no payload case for it, which is red on `main` and
        therefore on every PR (`python-ci-gate` aggregates the matrix).

        Two groups of assertions, because `ok: true` alone would be a status
        assertion:
          * the WRITE's receipt names the membership it created (2 members), the
            WORD and the CHARGE the source bucket permits (hasPart -> impl), and
            returns the set id;
          * the READ (`graph_overview(section='choices', read='browse')`) lists a
            ROW for that set id naming the source and the same member count —
            i.e. the row is readable back through the door a caller actually uses.

        ⛔ This CASE arms the journal the write requires; without one the door's
        correct answer is the `journal unavailable` refusal, which asserts nothing
        about a payload. It is armed here and not in `seeded` on purpose: see the
        comment on the `setenv` below.
        """
        # ── arm the journal FOR THIS CASE ONLY ──────────────────────────────
        # `tortoise_choices` REFUSES to write a set on a journal-less store by
        # design (`choice_sets.set_write`: "journal unavailable … so nothing could
        # survive a rebuild"), so a payload case needs one. It is armed HERE rather
        # than in `seeded` because that fixture is SHARED — and sharing it cost
        # exactly this: `tests/test_mcp_surface_eval.py` imports `seeded` and its
        # `tortoise_choices` row asserts the journal-less REFUSAL
        # (`evals/mcp-surface/cases.py`). A fixture-wide journal makes that refusal
        # UNREACHABLE, so the row reds `anchor absent` instead — MEASURED on a
        # pristine `main` + this PR's previous head, on
        # `tests/test_mcp_surface_eval.py::test_the_tool_answers_what_its_contract_states`
        # (the 28-row table): `1 failed, 27 passed`; and the whole 29-test file
        # `29 passed` once the arming moved here.
        #
        # The MCP door's org SDK resolves its journal PER REQUEST from this variable
        # (`mcp_auth._journal_path_for` -> `config._resolve_event_log_path`), and the
        # fixture makes no request of its own (it seeds through the SDK directly), so
        # setting it here still reaches the SDK this case drives.
        monkeypatch.setenv("TORTOISE_EVENT_LOG_BASE_DIR", str(tmp_path / "events"))
        door, s, _ = seeded
        status, out = door.call("tortoise_choices", {
            "operation": "add",
            "word": "hasPart",
            "source": s["object"],
            "members": [s["claim"], s["claim2"]],
        })
        assert status == 200, out
        assert out.get("ok") is True, out
        set_id = out.get("set_id")
        assert set_id, out
        receipt = out.get("receipt") or ""
        # ⛔ ANCHORED, not a bare substring: the row count is the contract, the
        # wording is not. `_receipt` renders the create clause as
        # `{members} {_plural(members, 'member')}` (so `2 members` here), and the
        # leading separator keeps a pluralisation rewording green while a
        # MISCOUNT reds — a bare `2 member` also matched `12 members` (measured).
        assert " · 2 member" in receipt, receipt
        assert "hasPart" in receipt, receipt
        assert "coherence" in receipt, receipt

        status, read = door.call("tortoise_graph_overview",
                                 {"section": "choices", "read": "browse"})
        assert status == 200, read
        # ⛔ THE ROW, not the whole block: the read also appends a summary
        # trailer (`1 set · 2 members across them`), so asserting the count on
        # the joined text is satisfied by the trailer alone (measured).
        row = next((ln for ln in (read.get("lines") or []) if set_id in ln), "")
        assert row, (set_id, read)
        assert "Widget" in row, row            # the SOURCE the set was minted from
        assert "| 2 member" in row, row          # the row's own column separator
        # ⛔ The WORD and CHARGE must be asserted from the ROW, not from the
        # receipt: `_receipt` builds that clause from the CALL's locals, so a
        # receipt-only assertion passes on a write whose stored record carries a
        # different word (measured: emitting `competesWith` kept the receipt
        # assertion green). The row is rendered from the fold, so it is the half
        # that proves the permitted word/charge LANDED.
        assert "| hasPart | coherence |" in row, row

    def test_event_write_is_readable_back(self, seeded):
        door, _s, _ = seeded
        status, out = door.call("tortoise_create_entity",
                                {"type": "event", "name": "Capstone Event",
                                 "props": {"eventKind": "core:action"}})
        assert status == 200
        new_id = (out.get("node") or out).get("id")
        assert new_id, out
        status, got = door.call("tortoise_get_entity",
                                {"id": new_id, "type": "event"})
        assert got.get("id") == new_id, got

    def test_document_write_is_readable_back(self, seeded):
        door, _s, _ = seeded
        status, out = door.call("tortoise_create_entity",
                                {"type": "document", "name": "Capstone Doc",
                                 "props": {"documentKind": "note"}})
        assert status == 200
        node = out.get("node") or out
        new_id = node.get("id")
        assert new_id, out
        status, got = door.call("tortoise_get_entity",
                                {"id": new_id, "type": "entity"})
        assert got.get("id") == new_id, got

    def test_point_write_carries_the_one_belief_kind(self, seeded):
        """A point is `:Point {pointKind: statement}` — ONE belief kind, never a
        new one (#10977 / comment 6781757043)."""
        door, _s, _ = seeded
        _status, out = door.call("tortoise_create_entity",
                                {"type": "point",
                                 "name": "One belief kind, asserted."})
        node = out.get("node") or out
        assert node.get("pointKind") == "statement", out

    def test_operator_write_returns_an_id_the_get_lane_reads_back(self, seeded):
        """`create_operator` over a FRESH pair (the seeded pair already carries
        IMPL, and the mechanism set is closed — #12067)."""
        door, _s, _ = seeded
        a = door.call("tortoise_create_entity",
                      {"type": "point", "name": "Operator source claim."})[1]
        b = door.call("tortoise_create_entity",
                      {"type": "point", "name": "Operator target claim."})[1]
        a_id = (a.get("node") or a)["id"]
        b_id = (b.get("node") or b)["id"]
        status, out = door.call("tortoise_link_entities",
                                {"relation": "NAND", "from_id": a_id,
                                 "target_ids": [b_id]})
        assert status == 200
        node = out.get("node") or out
        new_id = node.get("id")
        assert new_id, out
        status, got = door.call("tortoise_get_entity",
                                {"id": new_id, "type": "operator"})
        assert got.get("id") == new_id, got
        assert got.get("op_type") == "NAND", got

    def test_create_edge_writes_a_typed_relation(self, seeded):
        """Asserts the edge the tool's REPLY carries, plus the `created` flag.

        ⛔ `created` is NOT a creation flag for the writer THIS ARM HITS: on a SCALAR
        `to_id`, `produces` routes to the structural plain-edge writer `create_edge`,
        whose `created` comes from `MERGE … RETURN count(*) > 0` and is TRUE on an
        idempotent re-MERGE of an already-linked pair (`projection/edges.py`; pinned by
        `tests/test_9553_class4_structural_edge_carrier.py`, which asserts the
        second identical call is `created is True` while the edge count stays
        one). So a NO-OP passes here — this arm does not catch it, and a
        docstring saying it did was measured false in #15367's review cycle 3.
        ⚠️ Do NOT widen that to the whole tool. The door picks its writer from the
        relation AND the target shape, and only two of those writers hand back a
        `created` key AT ALL:
        (1) a scalar `to_id` + `produces` → the structural plain-edge writer
        `create_edge`, above — whose `created` reports RESOLUTION, not creation;
        (2) a scalar `IMPL`/`NAND` → `_create_direct_edge` ("OPERATOR-LESS direct
        IMPL/NAND **epistemic** edge"), the only one here whose
        `created = (pre[0][0] == 0)` IS a genuine CREATION flag and whose re-link
        answers `created=False`, `deduped=True`;
        (3) anything that mints a CARRYING OPERATOR → `sdk._create_operator`, whose
        reply has no `created` key at all: a LIST target (`target_ids=`, or a list
        `to_id`) at ANY count, a scalar EPISTEMIC MEANING (`supports`, `refutes`, … —
        `sdk.link_entities`'s `_EPISTEMIC_RELATION_MEANINGS`), or an explicit
        `operator=true`.
        ⛔ The operator reply is the operator's own point, not an envelope —
        `{id, is_operator, op_type, direction, direction_basis, status}` — which is why
        the NAND arm above reads `out.get("node") or out`. And this test never reaches
        the SDK's other writers (`wasDerivedFrom` → the derivation writer;
        `references` + `entity_label` → the provenance writer); neither returns
        `created` either. So `produces` alone does not name a writer, and `created` is a
        CREATION flag on (2) alone — on (1) it reports resolution, which is the whole
        reason this docstring warns instead of asserting.

        ⛔ It cannot catch a WRONGLY-DIRECTED edge: the reply's `edge` is a
        function of the tokens THIS CALL passed — the ids as given, and the door's
        resolved spelling of the caller's token, resolved against the DECLARED
        relation table (`relation_guards.canonical_predicate`) and never read from
        the graph — so all three assertions below hold of a write that landed
        reversed. They pin what the door REPORTS about the call it made, not the
        edge on the graph. What the arm DOES catch: a door that throws or returns an
        error envelope, one that renames the token or the ids in its reply, and one
        that hands the writer an endpoint which resolves to nothing — that last one
        is what the `created` assertion above reds on (`projection/edges.py` returns
        `False` when either endpoint lookup is empty). What it cannot catch is
        anything about the edge ON the graph. `tortoise_link_entities` has no get
        lane of its own, so a readback would have to walk the edge from a point;
        that gap is recorded here rather than claimed as coverage."""
        door, s, _ = seeded
        status, out = door.call("tortoise_link_entities",
                                {"relation": "produces", "from_id": s["claim"],
                                 "to_id": s["object"]})
        assert status == 200
        assert not (isinstance(out, dict) and out.get("error")), out
        edge = out.get("edge") or {}
        assert edge.get("relation") == "produces", out
        assert edge.get("from") == s["claim"], out
        assert edge.get("to") == s["object"], out
        assert out.get("created") is True, out

    def test_update_knowledge_lands_and_is_read_back(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_update_knowledge",
                                {"id": s["claim"],
                                 "props": {"topic": "capstone-updated"}})
        assert status == 200
        assert out.get("id") == s["claim"], out
        status, got = door.call("tortoise_get_entity",
                                {"id": s["claim"], "type": "point"})
        assert got.get("topic") == "capstone-updated", got

    def test_supersede_reports_the_correction_it_made(self, seeded):
        door, s, _ = seeded
        new = door.call("tortoise_create_entity",
                        {"type": "point", "name": "The corrected claim."})[1]
        new_id = (new.get("node") or new)["id"]
        status, out = door.call("tortoise_supersede_knowledge",
                                {"old_id": s["claim2"], "new_id": new_id})
        assert status == 200
        assert out.get("invalidated") is True, out
        assert out.get("id") == s["claim2"], out
        assert out.get("corrected_by") == new_id, out

    def test_supersede_object_arm_reports_the_family_supersede(self, seeded):
        """`old_id` dispatches on the OLD node's label (the `transfer_edges` contract
        on `tortoise_supersede_knowledge` states it; the SDK performs it):
        a Point gets the CORRECTS arm, an Object/Subject gets the FAMILY arm,
        whose payload is a different one
        (``{superseded, id, label, superseded_by, superseded_at}``). The Point
        case above never touches it, so the family arm was unasserted.

        The successor is created over the wire, and the write is read back —
        the payload alone would pass on a supersede that reported the
        transition without applying it."""
        door, s, _ = seeded
        made = door.call("tortoise_create_entity",
                         {"type": "object", "name": "Widget v2"})[1]
        successor = (made.get("node") or made)["id"]
        status, out = door.call("tortoise_supersede_knowledge",
                                {"old_id": s["object"], "new_id": successor})
        assert status == 200
        assert out.get("superseded") is True, out
        assert out.get("id") == s["object"], out
        assert out.get("label") == "Object", out
        assert out.get("superseded_by") == "Widget v2", out
        assert out.get("superseded_at"), out
        assert "invalidated" not in out, (
            f"the POINT arm answered an Object supersede: {out}")
        status, got = door.call("tortoise_get_entity",
                                {"id": s["object"], "type": "entity"})
        assert got.get("status") == "superseded", got
        assert got.get("supersededBy") == "Widget v2", got

    def test_supersede_dry_run_previews_the_family_arm_and_writes_nothing(
            self, seeded):
        """`dry_run=True` previews the SAME arm: it must name which arm it would
        run and change nothing. A preview that answered generically (or that
        applied the write) would pass a status-only check and fail a person
        reading it before deciding."""
        door, s, _ = seeded
        made = door.call("tortoise_create_entity",
                         {"type": "object", "name": "Gadget v2"})[1]
        successor = (made.get("node") or made)["id"]
        status, out = door.call("tortoise_supersede_knowledge",
                                {"old_id": s["object"], "new_id": successor,
                                 "dry_run": True})
        assert status == 200
        assert out.get("dry_run") is True, out
        assert out.get("found") is True, out
        assert "family supersede" in str(out.get("would") or ""), out
        assert (out.get("target") or {}).get("superseded_by") == "Gadget v2", out
        assert "No changes were made" in str(out.get("note") or ""), out
        status, got = door.call("tortoise_get_entity",
                                {"id": s["object"], "type": "entity"})
        assert got.get("status") != "superseded", (
            f"a dry-run supersede mutated the node: {got}")

    def test_delete_dry_run_previews_the_seeded_node(self, seeded):
        """`dry_run` must not delete — the payload names what WOULD go, and a
        confirmation token proves the preview was computed against the node."""
        door, s, _sdk = seeded
        status, out = door.call("tortoise_delete_knowledge",
                                {"id": s["claim"], "dry_run": True})
        assert status == 200
        assert out.get("preview") is True, out
        assert out.get("deleted") is False, out
        assert out.get("id") == s["claim"], out
        assert out.get("confirmation"), out
        # still there
        status, got = door.call("tortoise_get_entity",
                                {"id": s["claim"], "type": "point"})
        assert got.get("id") == s["claim"], got

    def test_delete_confirm_arm_deletes_the_node_and_the_read_agrees(self, seeded):
        """The CONFIRMED half of the one destructive write on the surface — the
        only arm this file drove was `dry_run`, the one that changes nothing
        (``mcp_server.py:7037-7041``). Two behaviours V2 owns live only there:
        `_deletion.verify` must accept the token the PREVIEW issued, and
        `deleted` is computed from ``bool(result)``, so a falsy-but-correct
        delete reports ``deleted: False`` — the destructive write claiming it
        changed nothing while the row is gone.

        A throwaway node, so the seed every other arm reads stays intact."""
        door, _s, _ = seeded
        made = door.call("tortoise_create_entity",
                         {"type": "point", "name": "Doomed capstone claim."})[1]
        doomed = (made.get("node") or made)["id"]
        status, preview = door.call("tortoise_delete_knowledge",
                                    {"id": doomed, "dry_run": True})
        assert status == 200
        assert preview.get("found") is True, preview
        token = preview.get("confirmation")
        assert token, preview
        status, out = door.call("tortoise_delete_knowledge",
                                {"id": doomed, "confirmation": token})
        assert status == 200
        assert out.get("deleted") is True, out
        assert out.get("id") == doomed, out
        status, got = door.call("tortoise_get_entity",
                                {"id": doomed, "type": "point"})
        assert not (isinstance(got, dict) and got.get("id") == doomed), (
            f"the node the delete reported as deleted is still readable: {got}")

    def test_delete_refuses_a_token_issued_for_a_DIFFERENT_node(self, seeded):
        """``deletion.py:159`` binds the token to ONE target — the module's own
        contract is "it never falls through to a delete". Driven end to end
        because that binding is the whole point of the two-call protocol
        (#9660): a token minted for one claim must not destroy another."""
        door, s, _ = seeded
        _status, preview = door.call("tortoise_delete_knowledge",
                                     {"id": s["claim"], "dry_run": True})
        token = preview["confirmation"]
        status, out = door.call("tortoise_delete_knowledge",
                                {"id": s["claim2"], "confirmation": token})
        assert status == 200
        # ⛔ The WIRE SHAPE, not only the wording (`#13886` r8, F2). This
        # refusal is a bare-string answer, and `_text_of` renders a dict too —
        # so before this line, reverting `_tool_payload`'s `_PlainText` to the
        # pre-r6 `{"_text": text}` left the row GREEN (measured: 2 passed, the
        # file's red count unchanged). A `str` refusal is precisely what must
        # not satisfy a structured-payload arm; assert that here.
        assert isinstance(out, str) and not isinstance(out, dict), (
            f"a TEXT refusal must not arrive as a structured payload: {out!r}")
        assert "different item" in _text_of(out), out
        status, still = door.call("tortoise_get_entity",
                                  {"id": s["claim2"], "type": "point"})
        assert still.get("id") == s["claim2"], still

    def test_delete_refuses_a_bogus_token_and_destroys_nothing(self, seeded):
        """A malformed token is a REFUSAL, not a delete — asserted on the node,
        not on the error text alone: a handler that raised after deleting would
        pass a message-only check."""
        door, s, _ = seeded
        status, out = door.call("tortoise_delete_knowledge",
                                {"id": s["claim"],
                                 "confirmation": "not-a-token"})
        assert status == 200
        assert isinstance(out, str) and not isinstance(out, dict), (
            f"a TEXT refusal must not arrive as a structured payload: {out!r}")
        assert "not a deletion confirmation token" in _text_of(out), out
        status, still = door.call("tortoise_get_entity",
                                  {"id": s["claim"], "type": "point"})
        assert still.get("id") == s["claim"], still

    def test_diary_write_arm_round_trips_through_diary_read(self, seeded):
        """The 6th `create_entity` arm (`type='diary'`) — the absorbed
        `tortoise_diary_write` door. Seeding a diary through the SDK would
        bypass the transport and leave the whole write arm unproven."""
        door, _s, _ = seeded
        status, out = door.call("tortoise_create_entity",
                                {"type": "diary",
                                 "name": "A diary entry written over the wire.",
                                 "props": {"authoredBy": "wire-author"}})
        assert status == 200
        node = out.get("node") or out
        assert node.get("pointKind") == "diary", out
        assert node.get("authoredBy") == "wire-author", out
        status, rows = door.call("tortoise_list_knowledge",
                                 {"kind": "diary", "agent": "wire-author"})
        assert node["id"] in _ids(rows), rows

    def test_register_source_returns_the_seeded_url(self, seeded):
        door, _s, _ = seeded
        url = "https://example.test/capstone-source"
        status, out = door.call("tortoise_register_source",
                                {"url": url, "sourceKind": "web"})
        assert status == 200
        assert out.get("url") == url, out
        assert out.get("sourceKind") == "web", out

    def test_manage_source_trust_returns_the_tier_it_wrote(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_manage_source_trust",
                                {"url": s["source"], "tier": "high"})
        assert status == 200
        assert out.get("url") == s["source"], out
        assert out.get("credibilityTier") == "T1", out

    def test_write_question_files_a_question_with_its_options(self, seeded):
        """`choice` is an INDEX into `options` — the wire contract the first
        probe got wrong (it sent a string and was refused by validation).

        Asserts the COUNTS: one decision, one point per option, one per
        evidence statement. A write that filed nothing would pass a
        no-error-only check.
        """
        door, _s, _ = seeded
        status, out = door.call("tortoise_write_question",
                                {"options": ["Ship it", "Hold it"],
                                 "evidence": ["The suite is green."],
                                 "choice": 0})
        assert status == 200
        assert not (isinstance(out, dict) and out.get("error")), out
        assert out.get("decision_id"), out
        assert len(out.get("option_ids") or []) == 2, out
        assert len(out.get("evidence_ids") or []) == 1, out
        # ⛔ #15147 S6: the decision is an EVENT and the options are ENTITIES, so
        # both halves of "it filed something" are read in their own lane. Reading
        # `decision_id` as a `point` used to work only because the retired shape
        # wrote a Point carrying `pointKind: 'option'` for each option.
        assert out.get("outcome") == out["option_ids"][0], out  # the id, not the index
        status, got = door.call("tortoise_get_entity",
                                {"id": out["decision_id"], "type": "event"})
        assert got.get("id") == out["decision_id"], got
        assert "decision" in str(got.get("eventKind") or ""), got
        status, opt = door.call("tortoise_get_entity",
                                {"id": out["option_ids"][0], "type": "entity"})
        assert opt.get("id") == out["option_ids"][0], opt

    def test_record_decision_records_against_a_real_approver(self, seeded):
        """`artifact_id` must name a real artifact (the seeded Object) — the
        refusal for a non-existent one names the id, which is what the first
        probe hit when it passed a Point id.

        Asserts the RECORD it wrote: the approval EVENT and the IMPL approval
        edge. "No error" would pass on a write of nothing.

        ⛔ #15147 S7 — the decision Point is GONE (design §1: the decision IS the
        event), so `decision_point_id` is present in the reply and `None`, and the
        read-back that proves the record exists goes through `event_id`. The key
        is asserted rather than merely ignored: dropping it would break callers
        that read it, which is a different change from making it null.
        """
        door, s, _ = seeded
        status, out = door.call("tortoise_record_decision",
                                {"approver_id": s["subject"],
                                 "artifact_id": s["object"],
                                 "point_ids": [s["claim"]],
                                 "decision_content": "Approved by the capstone."})
        assert status == 200
        assert not (isinstance(out, dict) and out.get("error")), out
        assert out.get("event_id"), out
        assert "decision_point_id" in out and out["decision_point_id"] is None, out
        assert len(out.get("impl_operator_ids") or []) == 1, out
        status, got = door.call("tortoise_get_entity",
                                {"id": out["event_id"], "type": "event"})
        assert got.get("id") == out["event_id"], got
        assert got.get("eventKind") == "humanApproval", got

    def test_choices_REFUSES_a_set_whose_membership_could_not_survive_a_rebuild(self, seeded):
        """The 28th door (#15195) over this fixture, which arms NO event log.

        ⛔ The refusal IS the assertion, and it is the product's fail-closed rule, not
        a gap: a journal-less SDK would still write the `hasMember` rows and nothing
        would replay them, so after the first rebuild every set reads empty —
        permanently. The door therefore writes NOTHING (no edge, no operator, no
        receipt) and names the recovery. The write path itself is covered at the SDK
        level by `tests/test_15195_choice_sets.py`, whose lane arms a log; what this
        row adds is that the DOOR is reachable over the tenant transport and answers a
        named value rather than an exception or an unrebuildable write.
        """
        door, s, _ = seeded
        status, out = door.call("tortoise_choices",
                                {"operation": "add", "word": "competesWith",
                                 "source": s["subject"],
                                 "members": [s["claim"], s["object"]]})
        assert status == 200
        assert not (isinstance(out, dict) and out.get("error")), out
        assert out.get("ok") is False, out
        assert "journal unavailable" in out["receipt"], out
        assert "arm the event log" in out["receipt"], out
        # …and nothing was written on the way to that refusal.
        _status, read = door.call("tortoise_graph_overview", {"section": "choices"})
        assert read.get("lines") == [], read

    # ⛔ THE `tortoise_ingest` CASE WAS REMOVED HERE (#15367). #14919 archived the
    # door — `POST /v1/graphs/{graph_id}/ingest` is its destination (#15164) — so
    # this file cannot drive it: the door answers a `_PlainText` refusal and
    # `out.get("batch_id")` raised `AttributeError`, red on main since #15164.
    # The assertion it carried (a real bundle's receipt counted it AND its id is
    # readable back) did not die with it: it lives on the route's own suite,
    # `test_14919_rest_ingest.py::test_the_route_writes_the_same_bundle_the_door_did`,
    # which now reads the created point back by id. #15367 option 2, not option 1.
    def test_mine_from_session_files_a_real_item(self, seeded):
        """The raw-TRANSCRIPT arm is stdio-only BY DESIGN; the `items=` arm is
        the one served over HTTP.

        `items` entries are `{wing, room, content}` DICTS (sdk
        `_check_checkpoint_items`), not strings — a list of strings is refused
        with code -32008, and an earlier draft's only assertion ("not the
        stdio-only error") passed on that refusal. This asserts the write.
        """
        door, _s, _ = seeded
        status, out = door.call("tortoise_ingest_knowledge",
                                {"items": [{"content":
                                            "A mined statement from the capstone."}]})
        assert status == 200
        assert not (isinstance(out, dict) and out.get("error")), out
        assert out.get("filed") == 1, out
        assert out.get("duplicates") == 0, out

        # the dedup contract: the same item again is a duplicate, not a misfile
        status, again = door.call("tortoise_ingest_knowledge",
                                  {"items": [{"content":
                                              "A mined statement from the capstone."}]})
        assert again.get("filed") == 0 and again.get("duplicates") == 1, again


# ══════════════════════════════════════════════════════════════════════════
# 5 — GRAPH OVERVIEW: one case per `section=` arm
# ══════════════════════════════════════════════════════════════════════════

#: The `section=` table: every absorbed source, with the SHAPE its own door
#: returns. It is the parametrize TABLE itself, not a second copy beside it — the
#: previous cut carried a parallel 14-name tuple that nothing read, so it could
#: not fail under any mutant while reading as if the section set were bound.
_OVERVIEW_SECTIONS: dict[str, type] = {
    "taxonomy": dict,
    "structure": dict,
    "structure_check": list,
    "pointkinds": list,
    "tags": list,
    "sources": list,
    "namespaces": list,
    "graphs": list,
    "topics": dict,
    "health": dict,
    "status": dict,
    "stale": dict,
    "validate_domain": dict,
    "audit": dict,
    # #15195 added the section to `TortoiseSDK.GRAPH_OVERVIEW_SECTIONS` without a
    # case here, so this table covered 14 of the 15 sources the container served and
    # the bind below redded on `main` (measured at a296e8bcdd). The shape is the
    # section's own envelope (`{ok, receipt, lines}`) — a dict, like the other
    # envelope sections, NOT the bare list a few of them answer with.
    # #15195 — a READ section only. The WRITE door is `tortoise_choices`, which
    # the same owner ruling approved and which #15540 has since LANDED — the
    # frozen surface says so: `config/surface-manifest.yml` carries its
    # `tortoise_choices` row with `served: http` and `high_water_counts.tools`
    # (`docs/product/canonical-mcp-tools.md`'s amendment records the state BEFORE
    # that change, so it is not the pointer for this). The browse arm below
    # answers the landscape envelope through the org SDK; the door is the write
    # half — `TestWritesAreReadableBack::test_choices_REFUSES_a_set_whose_
    # membership_could_not_survive_a_rebuild` drives it over this transport.
    "choices": dict,
}

#: Sections the container SERVES that this row cannot drive through the tenant
#: HTTP transport, with the MEASURED mechanism. Recorded rather than asserted as
#: "something came back": over HTTP the refusal IS the correct payload, and its
#: code is what distinguishes it from a break.
_OVERVIEW_SECTION_GAPS: dict[str, str] = {
    "dream_health":
        "ARM GAP — MEASURED: `section='dream_health'` is REFUSED at the tenant "
        "HTTP transport with JSON-RPC -32004 (`This tool is not available over "
        "HTTP. Use the hosted REST API or stdio MCP.`), the same transport "
        "boundary that makes `tortoise_refresh_confidence` UNDRIVEN above. "
        "Nothing about the section is broken; this lane cannot reach it.",
}


class TestGraphOverviewSections:
    """Part A records `section=` as this target's discriminator — 15 absorbed
    sources, so a single-arm proof would be a token gesture.

    Each arm is asserted against the SHAPE ITS OWN DOOR returns, read off the
    live surface — not against a shared "something came back". An arm that
    drifted to another door's shape (a dict where a list belongs) fails.

    The table answers to the PRODUCT's own section set, not to itself:
    ``test_the_section_table_covers_every_source_the_container_serves`` binds it,
    so a section source added to the SDK reds this file until it gets a case or a
    recorded gap — the same anti-silence shape as ``_DRIVEN_BY_TEST``. Without
    that bind the table is 15 of the 16 sections the container serves, and the
    missing one is invisible.
    """

    def test_the_section_table_covers_every_source_the_container_serves(self):
        """`driven ∪ gaps == served`, exactly — and the served set is not
        hand-typed here: it is `TortoiseSDK.GRAPH_OVERVIEW_SECTIONS` PLUS
        `mcp_server._OVERVIEW_TRANSPORT_ONLY_SECTIONS`, the pair
        `tests/test_11609_read_containers.py` already pins in both directions.

        A section source added to the product with no case and no gap fails this,
        which is what stops the table from being a 15-of-16 hand-typed list.
        """
        from tortoise import mcp_server as ms
        served = set(TortoiseSDK.GRAPH_OVERVIEW_SECTIONS) | set(
            ms._OVERVIEW_TRANSPORT_ONLY_SECTIONS)
        driven = set(_OVERVIEW_SECTIONS)
        assert driven | set(_OVERVIEW_SECTION_GAPS) == served, (
            "section source(s) served by the container with no case and no "
            f"recorded gap: {sorted(served - driven - set(_OVERVIEW_SECTION_GAPS))}"
            "; recorded gap(s) the container no longer serves: "
            f"{sorted(set(_OVERVIEW_SECTION_GAPS) - served)}")
        assert not (driven & set(_OVERVIEW_SECTION_GAPS)), (
            "a section is both driven and recorded as a gap: "
            f"{sorted(driven & set(_OVERVIEW_SECTION_GAPS))}")

    def test_the_dream_health_gap_is_the_measured_refusal(self, seeded):
        """The recorded gap must be the OBSERVED answer, not a note: -32004 over
        the tenant transport. If the section ever starts answering here the gap is
        stale, and this arm is what notices."""
        door, _, _ = seeded
        _, out = door.call("tortoise_graph_overview",
                           {"section": "dream_health"})
        text = json.dumps(out)
        assert "-32004" in text or "not available over HTTP" in text, (
            f"the recorded gap is stale — `dream_health` answered: {out!r}")


    @pytest.mark.parametrize("section,expected", sorted(_OVERVIEW_SECTIONS.items()))
    def test_each_section_answers_its_own_type(self, seeded, section, expected):
        door, s, _ = seeded
        args = {"section": section}
        if section == "validate_domain":
            args["domain"] = "dev"
        if section == "topics":
            args["entity_id"] = s["claim"]
        status, out = door.call("tortoise_graph_overview", args)
        assert status == 200
        # An ERROR envelope is a dict, so a bare isinstance check would accept
        # `{"error": …}` for every dict-shaped arm. This parametrized type check
        # is a SHAPE gate, never the whole assertion: every member of the table
        # has a content test below that reads the seeded graph back out —
        # `structure_check` included (`test_structure_check_section_reports_the_
        # seeded_orphan`), which is what the r6 review found missing when this
        # comment admitted the type check was that arm's ONLY assertion
        # (`#13886` F3).
        assert not (isinstance(out, dict) and "error" in out), (
            f"section={section!r} answered an error envelope: {out!r}")
        assert isinstance(out, expected), (
            f"section={section!r} answered {type(out).__name__}, expected "
            f"{expected.__name__}: {out!r}")

    def test_choices_section_answers_the_empty_landscape_and_its_guidance(self, seeded):
        """`choices` is a TABLE member, so the type check is not its assertion.

        #15195 approved the section (#15519); the row above is a SHAPE gate, and this
        file's own bind says every member has a content test below it. No set is
        seeded — the write path needs an armed event log this fixture does not have —
        so the correct answer here is the EMPTY landscape plus the arm's own guidance,
        asserted by VALUE the same way `tags`' empty list is. A wrong dict door cannot
        produce either. The non-empty landscape is covered at the SDK level by
        `tests/test_15195_choice_sets.py` (`test_the_choices_read_defaults_to_browse`).
        """
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                 {"section": "choices"})
        assert out.get("ok") is True, out
        assert out.get("lines") == [], out
        assert "no sets recorded" in out["receipt"], out
        assert "start one with" in out["receipt"], out

    def test_taxonomy_section_counts_every_seeded_kind(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "taxonomy"})
        assert out.get("Point", 0) >= 3, out
        assert out.get("Object", 0) >= 1, out
        assert out.get("Subject", 0) >= 1, out
        assert out.get("Source", 0) >= 1, out
        assert out.get("Event", 0) >= 1, out

    def test_stale_section_answers_its_envelope(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "stale"})
        assert set(out) >= {"stale", "count", "cutoff", "limit"}, out
        assert isinstance(out["stale"], list), out
        assert out["count"] == 0, out

    def test_graphs_and_namespaces_name_the_served_tenant(self, seeded):
        door, s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                 {"section": "graphs"})
        assert f"org_{s['org']}" in {str(g) for g in out}, out
        _status, ns = door.call("tortoise_graph_overview",
                              {"section": "namespaces"})
        assert all(isinstance(r, dict) for r in ns), ns
        assert all("namespace" in r for r in ns), ns

    def test_tags_section_answers_an_empty_list_when_none_are_seeded(self, seeded):
        """No tag is seeded, so `[]` is correct — asserted as the list value so
        a crash or an envelope still fails."""
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "tags"})
        assert out == [], out

    def test_structure_check_section_reports_the_seeded_orphan(self, seeded):
        """The container's `section='structure_check'` arm is the same read as
        `tortoise_check_structure`, and it is the one WRAP member of the table —
        so the type gate above proved only that it answers a list (`#13886` r6,
        F3). The seeded orphan `useCase` must be in it."""
        door, s, _ = seeded
        status, out = door.call("tortoise_graph_overview",
                                {"section": "structure_check"})
        assert status == 200
        assert isinstance(out, list), out
        by_id = {r.get("id"): r for r in out if isinstance(r, dict)}
        assert s["use_case"] in by_id, (
            f"the seeded orphan useCase is not in the section report: {out}")
        assert by_id[s["use_case"]].get("type") == "orphan_use_case", out

    def test_structure_section_counts_the_seeded_operator(self, seeded):
        """The seeded IMPL operator must be visible here — that is the arm's
        whole question."""
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "structure"})
        assert out.get("operators") == 1, out
        assert out.get("total", 0) >= 3, out

    def test_pointkinds_section_counts_the_seeded_statements(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "pointkinds"})
        assert isinstance(out, list) and out, out
        by_kind = {row["kind"]: row["count"] for row in out
                   if isinstance(row, dict) and "kind" in row}
        assert by_kind.get("statement", 0) >= 2, out

    def test_status_section_names_the_served_graph(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "status"})
        assert out.get("connected") is True, out
        assert isinstance(out.get("counts"), dict), out
        assert out.get("total_entities", 0) > 0, out
        assert out.get("namespace"), out

    def test_topics_section_echoes_the_seeded_entity(self, seeded):
        door, s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "topics",
                                 "entity_id": s["claim"]})
        assert out.get("id") == s["claim"], out
        assert "neighbors" in out, out

    def test_validate_domain_accepts_a_real_domain(self, seeded):
        """`validate_domain` takes a DOMAIN NAME from the pack set; `core` is
        not one and is refused by name. Proving the arm needs a real domain."""
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "validate_domain",
                                 "domain": "dev"})
        assert out.get("domain") == "dev", out
        assert out.get("ok") is True, out
        assert isinstance(out.get("violations"), list), out

    def test_unknown_domain_is_refused_naming_the_valid_set(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "validate_domain",
                                 "domain": "core"})
        assert isinstance(out, dict) and "error" in out, out
        assert "known:" in out["error"], out

    def test_audit_section_walks_the_seeded_nodes(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "audit"})
        assert out.get("node_count", 0) >= 3, out
        assert out.get("edge_count", 0) >= 2, out
        assert isinstance(out.get("checks"), list), out

    def test_combined_summary_counts_the_seeded_nodes(self, seeded):
        """No `section=` → the combined summary. It must COUNT the seed: a
        Point count of zero over a seeded graph is the wrong-payload failure."""
        door, _s, _ = seeded
        status, out = door.call("tortoise_graph_overview", {})
        assert status == 200
        assert isinstance(out, dict), out
        taxonomy = out.get("taxonomy")
        assert isinstance(taxonomy, dict), out
        assert taxonomy.get("Point", 0) >= 3, out
        assert taxonomy.get("Source", 0) >= 1, out
        assert taxonomy.get("Object", 0) >= 1, out
        # every section folded into the summary keeps its own shape
        for key in ("structure", "pointkinds", "tags", "sources"):
            assert key in out, f"combined summary dropped {key!r}: {out}"

    def test_health_section_reports_ok_against_the_seeded_graph(self, seeded):
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "health"})
        assert out.get("status") == "ok", out
        assert out.get("falkordb") == "connected", out
        assert isinstance(out.get("graph_size"), int) and out["graph_size"] > 0, out

    def test_sources_section_contains_the_seeded_source(self, seeded):
        door, s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "sources"})
        assert isinstance(out, list), out
        assert s["source"] in {
            row.get("url") for row in out if isinstance(row, dict)}, out

    def test_dream_health_section_is_http_excluded(self, seeded):
        """The one `section=` value that is NOT servable on this lane. Recorded
        as an explicit refusal assertion, never silently skipped."""
        door, _s, _ = seeded
        _status, out = door.call("tortoise_graph_overview",
                                {"section": "dream_health"})
        assert isinstance(out, dict) and "error" in out, out
        assert "HTTP" in str(out["error"]), out


# ══════════════════════════════════════════════════════════════════════════
# 6 — CONFIDENCE: each argument-arm
# ══════════════════════════════════════════════════════════════════════════

#: The `mode=` values the `recall=True` arm dispatches on, and which assertion
#: shape drives each. Bound to the CONTAINER's own tuple
#: (`mcp_server._RECALL_MODES`) by the bind test below — the table does not
#: answer to itself (`#13886` r6, F5).
_RECALL_MODE_SHAPES: dict[str, str] = {
    "state": "state_family",
    "gaps": "state_family",
    "custom": "state_family",
    "subgraph": "subgraph",
}

#: The three state-family modes share ONE payload assertion; `subgraph` has its
#: own shape. Derived from the table so the two cannot drift apart.
_RECALL_STATE_FAMILY = tuple(
    mode for mode, shape in _RECALL_MODE_SHAPES.items()
    if shape == "state_family")


class TestConfidenceArms:

    def test_the_recall_mode_table_is_the_containers_mode_set(self):
        """`driven == mcp_server._RECALL_MODES`, exactly.

        Same anti-silence bind as the `section=` and search `mode=` tables
        (`#13886` r6, F5): the recall cases below answer only to themselves, so a
        mode the container adds — or one this file drops — was invisible, while
        the refusal case below asserts the served set from the CONTAINER's own
        message. `_RECALL_MODES` is the tuple that message is built from
        (`mcp_server.py:5637`), so binding to it makes the two agree by
        construction rather than by hand.
        """
        from tortoise import mcp_server as ms

        assert set(_RECALL_MODE_SHAPES) == set(ms._RECALL_MODES), (
            "the recall `mode=` table and the container's own mode set disagree: "
            f"{sorted(set(_RECALL_MODE_SHAPES) ^ set(ms._RECALL_MODES))}")

    def test_default_arm_lists_confidence_for_the_seeded_points(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence", {})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["claim"] in _ids(out), out

    def test_rank_options_serves_a_scenario_BASIS_for_every_option(self, seeded):
        """S9's payload: one row per option of THAT decision, each carrying the
        number AND the marker that says where the number came from.

        Two things separate this from `check_confidence`: the scope (one
        decision's menu, not the graph's beliefs) and the mandatory `basis` — a
        what-if number that arrived without one is indistinguishable from stored
        confidence, which is the one misreading the tool exists to prevent.
        Also asserts the write-nothing property at the DOOR: a second identical
        call returns the same numbers, and the decision's stored selection/status
        are unchanged by it.
        """
        door, s, _ = seeded
        status, out = door.call("tortoise_rank_options",
                                {"decision": s["rank_decision"]})
        assert status == 200
        assert isinstance(out, dict) and "error" not in out, out
        assert out.get("decision_id") == s["rank_decision"], out
        # ⛔ the selection is a LIST since #15195 (a decision may ratify a pool)
        assert out.get("selected") == [s["rank_options"][0]], out
        rows = out.get("options")
        assert isinstance(rows, list) and len(rows) == 2, out
        assert {r["option_id"] for r in rows} == set(s["rank_options"]), rows
        assert out.get("basis", {}).get("kind") == "scenario", out
        for row in rows:
            assert row.get("basis", {}).get("kind") == "scenario", row
            assert row["basis"].get("node"), row
            assert isinstance(row["basis"].get("ep_version"), int), row
            assert row.get("role") in {"selected", "rejected"}, row
            if row.get("confidence") is not None:
                assert 0.0 <= float(row["confidence"]) <= 1.0, row

        again_status, again = door.call("tortoise_rank_options",
                                        {"decision": s["rank_decision"]})
        assert again_status == 200
        assert again == out, (
            "the ranking is not read-only: a second call answered differently "
            f"({again} != {out})")

    def test_rank_options_refuses_something_that_is_not_a_decision(self, seeded):
        """The scope guard is part of the contract: a claim id, an object id and
        an OPEN decision (no `endedAt`, no outcome — legal, not rankable) are all
        refused BY NAME rather than answered with a menu of nothing."""
        door, s, _ = seeded
        for bad in (s["claim"], s["object"], s["event"]):
            status, out = door.call("tortoise_rank_options", {"decision": bad})
            assert status == 200, (bad, status, out)
            assert isinstance(out, dict) and "error" in out, (bad, out)
            assert bad in json.dumps(out), (
                f"the refusal must name the id that was refused: {out}")

    def test_claim_id_arm_returns_the_confidence_FOR_that_claim(self, seeded):
        """The calibrated seed must produce real confidence numbers — a claim
        id that came back with the uncalibrated refusal would mean the arm
        cannot serve the happy path at all."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence",
                                {"claim_id": s["calibrated"]})
        assert status == 200
        assert isinstance(out, dict), out
        assert "error" not in out, (
            "the calibrated seed must not trip the uncalibrated refusal: "
            f"{out}")
        assert 0.0 <= float(out["mean"]) <= 1.0, out
        assert float(out["variance"]) >= 0.0, out
        assert float(out["alpha"]) > 0 and float(out["beta"]) > 0, out
        assert float(out["effective_n"]) > 0, out

    def test_claim_id_arm_refuses_an_uncalibrated_point_BY_NAME(self, seeded):
        """The refusal IS the payload here: it must name the point and the
        remedy. Per-claim scoping (#7739) is only proven if the refusal names
        THIS claim — the pre-#7739 whole-graph refusal would pass a check that
        merely looked for the word "uncalibrated"."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence",
                                {"claim_id": s["claim"]})
        assert status == 200
        assert isinstance(out, dict), out
        text = json.dumps(out)
        assert "uncalibrated" in text, out
        assert "calibrate_summary" in text, out
        assert s["claim"] in text, (
            "the refusal must name the claim it was asked about: " f"{out}")
        assert s["calibrated"] not in text, (
            "the refusal named a DIFFERENT claim — scoping is not per-claim: "
            f"{out}")

    def test_session_arm_returns_the_diary_and_prior_state(self, seeded):
        """`no_prior_sessions` must be FALSE (the seed has points) and the
        seeded claim must appear in `recent_points` — an arm blind to the graph
        returning `true` with no rows would pass a key-presence check."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence", {"session": True})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("no_prior_sessions") is False, out
        assert s["claim"] in _ids(out.get("recent_points")), out

    def test_topic_arm_returns_the_decision_chain_for_the_topic(self, seeded):
        """`topic=` dispatches to `belief_timeline`, whose contract is the CONCLUDED
        decision EVENTS `aboutObject`-linked to the topic ENTITY — so the seed
        carries an Object plus a concluded decision Event wired to it, and the
        payload is asserted as that chain. (A node carrying a `topic=` property is
        not an entity and owns no edge: asserting its empty answer would have been
        a seed defect recorded as a measurement.)"""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence",
                               {"topic": s["topic"]})
        assert status == 200
        assert isinstance(out, list) and out, out
        # #15147 S7: the row is a decision EVENT, so what makes it a decision is
        # `eventKind`, and what makes it CONCLUDED is the date + a selection
        # (#15195 retired the single-valued `outcome` for `selectedIn` edges, so
        # the row serves `selected`, a LIST).
        assert all("decision" in str(r.get("eventKind") or "") for r in out), out
        assert all(r.get("endedAt") for r in out), out
        assert all(r.get("selected") for r in out), out
        contents = [r.get("content") or "" for r in out]
        assert any("capstone retrieval window" in c for c in contents), (
            "the chain must carry the seeded decision Event, not just any "
            f"concluded decisions: {out}")

    def test_recompute_arm_returns_confidence_numbers(self, seeded):
        """`recompute=True` refuses to be combined with `claim_id` — it selects its
        own arm — so it is driven alone, ANCHORED on the calibrated seed.

        The anchor is load-bearing: over HTTP with neither `factors` nor `anchors`
        the retired door short-circuits a clean request-scoped SDK to
        `diagnostic: "no_dirty_state_http"`, so an unanchored call would assert the
        short-circuit instead of the arm. The payload is what the arm EXISTS for:
        a per-point posterior, so a refusal envelope or an empty `confidences` map
        must fail this row."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence", {
            "recompute": True,
            # anchor the seeded CLAIM: it is the target of the seeded IMPL
            # operator, so the BFS selection from it reaches a real factor set.
            # An isolated anchor (one that reaches no factor) answers the
            # `no_factors` early return, which is a different arm.
            "anchors": [s["claim"]],
            # explicit opt-out: the arm's fail-closed default (True, #344) refuses
            # a subgraph containing an uncalibrated point, which would test the
            # calibration gate rather than the posterior this row is about.
            "require_calibration": False,
        })
        assert status == 200
        assert isinstance(out, dict), out
        assert "error" not in out, out
        assert out.get("diagnostic") != "no_dirty_state_http", out
        assert out.get("diagnostic") != "no_factors", out
        confidences = out.get("confidences")
        assert isinstance(confidences, dict) and confidences, out
        assert s["claim"] in confidences, out
        posterior = confidences[s["claim"]]
        assert isinstance(posterior, dict), posterior
        assert 0.0 <= float(posterior["mean"]) <= 1.0, posterior
        assert float(posterior["variance"]) >= 0.0, posterior

    @pytest.mark.parametrize("mode", _RECALL_STATE_FAMILY)
    def test_recall_arm_answers_the_seeded_claim(self, seeded, mode):
        """`recall=True` is the arm the retired ``tortoise_recall`` door retires
        INTO — the container (`tortoise_check_confidence`) declares the recall arm's
        own argument set (`_recall_only`) and dispatches it at its `if recall:` arm
        (`return tortoise_recall(`). It was the ONE
        documented arm this file drove nothing for, so the tool still read as
        covered while all four recall intents (``state | gaps | subgraph |
        custom``) carried no payload assertion anywhere.

        It is reachable over the tenant door: ``tortoise_recall`` carries no
        ``_transport_mode`` guard and no ``_http_excluded_error()``, so this is
        a measured gap in the row, not an environmental one.

        The three state-family modes are parameterised because ``gaps`` reads a
        DIFFERENT accessor (``recall_gaps``) under its own presets while
        ``custom`` skips the preset tuning — three queries behind one mode
        argument, and the ``mode`` the arm ECHOES is asserted alongside the
        seeded claim so a dispatch that clamped every mode to the default cannot
        pass by returning a well-formed payload of another arm."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence",
                                {"recall": True, "mode": mode,
                                 "query": "capstone"})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("mode") == mode, out
        rows = out.get("results")
        assert isinstance(rows, list) and rows, out
        by_id = {r.get("id"): r for r in rows if isinstance(r, dict)}
        assert s["claim"] in by_id, (
            "the state read must serve the seeded claim it matched by name — "
            f"got ids {sorted(str(k) for k in by_id)}")
        assert "capstone V2 lane" in (by_id[s["claim"]].get("content") or ""), \
            by_id[s["claim"]]

    def test_recall_arm_answers_the_subgraph_mode_shape(self, seeded):
        """``mode="subgraph"`` returns ``{nodes, edges, stats}`` — a DIFFERENT
        shape from the state/gaps/custom family, which is what makes it the
        mode that proves the arm CARRIES the caller's ``mode=`` instead of
        serving the default. The walk is anchored on the seeded IMPL: the
        source claim is the seed and the operator's target must be reachable."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence",
                                {"recall": True, "mode": "subgraph",
                                 "seed": s["claim"]})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("mode") == "subgraph", out
        assert "results" not in out, (
            f"the subgraph mode answered the state shape: {out}")
        node_ids = {n.get("id") for n in out.get("nodes") or []
                    if isinstance(n, dict)}
        assert s["claim"] in node_ids, out
        assert s["claim2"] in node_ids, (
            "the walk must reach the operator's target through the seeded "
            f"IMPL: {out}")
        assert out.get("edges"), out
        assert isinstance(out.get("stats"), dict), out

    def test_recall_arm_refuses_an_unknown_mode_naming_the_served_set(self, seeded):
        """The arm's own mode contract: an unknown mode is REFUSED and the
        refusal names the four it serves. An arm that answered the default for
        any mode string would pass a refusal-free check and hide a caller's
        typo."""
        door, _s, _ = seeded
        status, out = door.call("tortoise_check_confidence",
                                {"recall": True, "mode": "bogus"})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("mode") == "bogus", out
        error = str(out.get("error") or "")
        assert "not recognized" in error, out
        assert "state|gaps|subgraph|custom" in error, out

    def test_calibrate_arm_answers_the_calibration_view(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_check_confidence", {"calibrate": True})
        assert status == 200
        assert isinstance(out, list), out
        assert s["claim"] in _ids(out), out

    def test_calibrate_summary_lists_the_seeded_claim(self, seeded):
        """Asserts the ROWS — a `not None` / `isinstance` pair is satisfiable by
        every branch `_tool_payload` can return, so it proved nothing."""
        door, s, _ = seeded
        status, out = door.call("tortoise_calibrate_summary", {})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["claim"] in _ids(out), out
        assert all(isinstance(r, dict) for r in out), out
        assert all("calibrated" in r for r in out), out


# ══════════════════════════════════════════════════════════════════════════
# 7 — RELATIONSHIP + the remaining reads
# ══════════════════════════════════════════════════════════════════════════

class TestRelationshipsAndRemainingReads:

    def test_explore_connections_returns_the_seeded_entity(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_explore_connections",
                                {"node_id": s["claim"]})
        assert status == 200
        assert isinstance(out, dict), out
        assert out.get("entity", {}).get("id") == s["claim"], out

    def test_expand_relationships_returns_the_seeded_operator_edge(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_expand_relationships",
                                {"point_id": s["claim"]})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert s["claim2"] in {r.get("related_id") for r in out
                               if isinstance(r, dict)}, out
        assert s["operator"] in {r.get("operator_id") for r in out
                                 if isinstance(r, dict)}, out

    def test_adjust_relationship_requires_reason_then_writes_a_mitigation(
            self, seeded):
        """The modulation arm refuses a MAGNITUDE alone — that refusal IS the
        contract. With a reason it does not mutate the operator: it writes a
        MITIGATION Point carrying the declaration and the reason (measured on
        this head). Asserting "the operator changed" was wrong and would have
        reddened a correct implementation; asserting the returned mitigation is
        the payload this arm actually promises.

        ⚠️ RE-KEYED at #14936: the arm's closed choices replaced the free numeric
        `strength` on THIS (the live) door, so the request shape moved with it.
        `strong` projects exactly onto the old 0.50, so the derived
        `mitigation_strength` the arm stores is the same number a legacy caller
        wrote — which is what keeps this assertion comparable.
        """
        door, s, _ = seeded
        status, out = door.call("tortoise_adjust_relationship",
                                {"id": s["operator"], "magnitude": "strong"})
        assert status == 200
        assert isinstance(out, dict) and "reason" in str(out.get("error", "")), out

        status, mit = door.call("tortoise_adjust_relationship",
                                {"id": s["operator"], "magnitude": "strong",
                                 "charge": "decrease",
                                 "reason": "capstone V2 weakens the seeded edge"})
        assert status == 200
        assert not (isinstance(mit, dict) and mit.get("error")), mit
        assert mit.get("mitigation_magnitude") == "strong", mit
        assert mit.get("mitigation_charge") == "decrease", mit
        assert mit.get("mitigation_strength") == 0.5, mit
        assert "capstone V2 weakens the seeded edge" in str(mit.get("content")), mit
        assert mit.get("baseline_set") is True, mit
        # the mitigation is a real, readable point
        status, got = door.call("tortoise_get_entity",
                                {"id": mit["id"], "type": "point"})
        assert got.get("id") == mit["id"], got

    def test_review_link_candidates_answers_both_directions(self, seeded):
        """`add` is a LIST OF CANDIDATES, so a key-presence check proves only
        that the envelope exists (`#13886` r6, F3).

        ⛔ BOTH halves are ENGINEERED, because an incidental pass is not a
        measurement (`#13886` r8, F1 — the pre-r8 version of this row named
        `claim2`, which the seed CONNECTS via the IMPL operator, so
        `_review_add` excludes that pair by construction and the row's verdict
        came from an unengineered pair clearing the 0.72 band: measured RED on a
        box without the embeddings extra and GREEN on one with it, same test
        code):

        * ``review_pair`` — verbatim-identical, NO edge ⇒ the arm must PROPOSE
          it, naming the relation it suggests. Verbatim wording scores 1.000
          under the bge-small cosine AND under the TF-IDF fallback, so the
          assertion holds on a keyword-only box too;
        * ``{claim, claim2}`` — also verbatim-identical, but joined by the seeded
          IMPL ⇒ it must NOT be proposed. That is the ``connected`` skip in
          ``sdk._review_add``; with the pair BELOW the band (as it was before
          r8) removing the skip reddened nothing.

        The row's PAYLOAD invariants are asserted on the proposed pair as well,
        because "a row came back" is the key-presence check this row exists to
        replace: the similarity FLOOR the arm applied is the product's own
        default, the queue is ordered most-similar-first, and the row names the
        relation it suggests and the score it measured. (The endpoints' sorted
        shape is NOT asserted: a mutant that emits `(a, b)` unsorted stays green
        on this seed, so that assertion would be dead weight — rule 3.)

        `prune` stays empty — nothing superseded is seeded — and is asserted as
        the list a crash would break."""
        from tortoise.embeddings import DEFAULT_THRESHOLD

        door, s, _ = seeded
        status, out = door.call("tortoise_review_link_candidates", {})
        assert status == 200
        assert isinstance(out, dict), out
        add = out.get("add")
        assert isinstance(add, list) and add, out

        def _rows_touching(point_id):
            return [row for row in add if isinstance(row, dict)
                    and point_id in (row.get("from"), row.get("to"))]

        left, right = s["review_pair"]
        proposed = [row for row in _rows_touching(left)
                    if right in (row.get("from"), row.get("to"))]
        assert proposed, (
            "the seeded UNCONNECTED pair is not proposed by the link-candidate "
            f"read (left={left} right={right}): {out}")
        assert all(row.get("suggested_relation") for row in proposed), out

        connected_pairs = [row for row in _rows_touching(s["claim"])
                           if s["claim2"] in (row.get("from"),
                                              row.get("to"))]
        assert not connected_pairs, (
            "a pair that ALREADY shares the seeded IMPL operator was proposed "
            f"as a missing connection — the `connected` skip is not holding: "
            f"{connected_pairs}")

        # ── the proposed row's payload, not just its presence ──────────────
        assert len(proposed) == 1, proposed
        row = proposed[0]
        # the floor the arm applied is the PRODUCT's default (`DEFAULT_THRESHOLD`,
        # 0.72) — asserted over the whole queue, so dropping the filter (every
        # pair, including the 0.0-0.2 tail, becomes a "candidate") reds here
        assert all(float(r["similarity"]) >= DEFAULT_THRESHOLD
                   for r in add if isinstance(r, dict)), out
        # most similar first — a caller reading the head of the queue sees the
        # best candidate, which is the arm's documented ordering
        similarities = [float(r["similarity"]) for r in add
                        if isinstance(r, dict)]
        assert similarities == sorted(similarities, reverse=True), out
        # the row names the relation it suggests, and the score it measured
        assert row["suggested_relation"] == "IMPL", out
        assert f"{float(row['similarity']):.2f}" in row["reason"], out

        assert isinstance(out.get("prune"), list), out
        assert out["prune"] == [], out

    def test_get_historical_knowledge_answers_the_three_state_contract(self, seeded):
        """#11609 lane P7's row 5 — the point-in-time read, driven end to end.

        The contract is a THREE-STATE answer (`found` | `ambiguous` | `absent`) that a
        caller must branch on, so the assertions are on `status` and its coupling to
        `found`/`valid_point` rather than on one outcome: the seeded claim may or may not
        cover the date asked for, and a case that hard-coded one answer would be pinning
        the seed's clock, not the tool.
        """
        import datetime as _dt

        door, s, _ = seeded
        today = _dt.datetime.now(tz=_dt.UTC).date().isoformat()
        status, out = door.call("tortoise_get_historical_knowledge",
                                {"point_id": s["claim"], "at_date": today})
        assert status == 200, out
        assert isinstance(out, dict), out
        assert out.get("status") in {"found", "ambiguous", "absent"}, out
        assert isinstance(out.get("found"), bool), out
        if out["status"] == "found":
            assert (out.get("valid_point") or {}).get("id") == s["claim"], out
        if out["status"] == "ambiguous":
            assert "valid_point" not in out, out
            assert out.get("candidates"), out

    def test_events_poll_returns_the_seeded_journal(self, seeded):
        door, s, _ = seeded
        status, out = door.call("tortoise_poll_events", {})
        assert status == 200
        events = out.get("events") if isinstance(out, dict) else out
        assert isinstance(events, list) and events, out
        assert s["claim"] in json.dumps(events), out

    def test_diary_read_returns_the_seeded_entry(self, seeded):
        door, _s, sdk = seeded
        sdk._create_point("diary", "Diary read arm entry.", authoredBy="reader")
        status, out = door.call("tortoise_diary_read",
                                {"agent_name": "reader"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert any("Diary read arm" in str(r.get("content", ""))
                   for r in out if isinstance(r, dict)), out

    def test_list_graphs_returns_the_seeded_tenant_graph(self, seeded):
        """`list_graphs` reports the STORAGE namespace, which is `org_<org_id>`
        — not the bare org id `graph_overview(section='status')` reports."""
        door, s, _ = seeded
        status, out = door.call("tortoise_graph_overview", {"section": "graphs"})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert f"org_{s['org']}" in {str(g) for g in out}, out

    def test_list_namespaces_returns_the_pack_namespaces(self, seeded):
        door, _s, _ = seeded
        status, out = door.call("tortoise_list_namespaces", {})
        assert status == 200
        assert isinstance(out, list) and out, out
        assert all(isinstance(r, dict) for r in out), out
        assert all("namespace" in r for r in out), out

    def test_list_batches_answers_the_seeded_batch(self, seeded):
        """Asserting `rows == []` proved only that nothing was seeded. The
        fixture now ingests a real bundle, so the receipt's batch id must be IN
        the listing — an arm that dropped its rows, or served someone else's,
        reds here (`#13886` r6)."""
        door, s, _ = seeded
        status, out = door.call("tortoise_list_batches", {})
        assert status == 200
        rows = out.get("results") if isinstance(out, dict) else out
        assert isinstance(rows, (list, tuple)) and rows, out
        assert s["batch"] in {row.get("batch_id") for row in rows
                              if isinstance(row, dict)}, out

    def test_check_connection_reports_the_seeded_graph(self, seeded):
        """`isinstance(out.get("graph"), dict)` passes on `{}` (`#13886` r6, F3),
        so the resolved graph must NAME what the fixture provisioned: the
        storage graph is `org_<org_id>` and the namespace is the org the seeder
        opened."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_connection", {})
        assert status == 200
        assert out.get("connected") is True, out
        graph = out.get("graph")
        assert isinstance(graph, dict), out
        assert graph.get("name") == f"org_{s['org']}", out
        assert graph.get("namespace") == s["org"], out

    def test_check_structure_reports_the_seeded_orphan(self, seeded):
        """`check_structure` runs the product-strategy chain validators, so the
        CORRECT report against a graph holding no chain kinds is `[]` — and
        asserting that empty list proved only that the arm answers A LIST
        (`#13886` r6, F3). The seed carries one live `useCase` with no parent
        JTBD, so the report must NAME that rule and that node. A validator that
        stopped running, or one that flagged the wrong node, reds here."""
        door, s, _ = seeded
        status, out = door.call("tortoise_check_structure", {})
        assert status == 200
        assert isinstance(out, list), out
        by_id = {r.get("id"): r for r in out if isinstance(r, dict)}
        assert s["use_case"] in by_id, (
            "the seeded orphan useCase is not in the chain report: " f"{out}")
        assert by_id[s["use_case"]].get("type") == "orphan_use_case", out
        assert "no parent JTBD" in str(
            by_id[s["use_case"]].get("message") or ""), out

    def test_graph_set_recording_round_trips_BOTH_ways(self, seeded):
        """A one-way check passes on a hardcoded `{"recording": True}` payload;
        flipping it is what makes this a round trip.

        ⛔ `graph_id == graph_id` was the whole second assertion before r6
        (`#13886` F3), and `None == None` satisfies it. This key names no bound
        graph, so the DOCUMENTED fallback is the org DEFAULT graph — the value
        `default` — and that is what the field must carry. The unknown-graph arm
        is driven too, so the id is proven to be RESOLVED rather than echoed
        back unchecked."""
        door, _s, _ = seeded
        _status, on = door.call("tortoise_graph_set_recording",
                                {"recording": True})
        assert on.get("recording") is True, on
        assert on.get("graph_id") == "default", on
        _status, off = door.call("tortoise_graph_set_recording",
                                {"recording": False})
        assert off.get("recording") is False, off
        assert off.get("graph_id") == "default", off
        _status, unknown = door.call("tortoise_graph_set_recording",
                                     {"recording": True,
                                      "graph_id": "capstone-no-such-graph"})
        assert unknown.get("status") == 404, unknown
        assert "graph" in str(unknown.get("error") or "").lower(), unknown

    def test_manage_sources_lists_the_configured_sources(self, seeded,
                                                         sources_state):
        """Asserts the VALUES, not the key set.

        Both GitHub sources go through ONE ``_index_state`` helper, so reading
        the wrong state key keeps every key present and only the values move —
        the failure `tests/test_manage_sources_3540.py` records. The injected
        state is therefore deliberately NOT the product default.
        """
        state, _writes = sources_state
        state["github_indexed"] = True
        state["github_docs_indexed"] = False
        state["docs_enabled"] = False
        door, _s, _ = seeded
        status, out = door.call("tortoise_manage_sources", {"action": "list"})
        assert status == 200
        assert isinstance(out, dict), out
        sources = out.get("sources")
        assert isinstance(sources, dict), out
        assert set(sources) == {"github_issues", "github_documents",
                                "agent_sessions"}, sources
        for row in sources.values():
            assert {"label", "enabled"} <= set(row), row
        # each GitHub source from ITS OWN index key and ITS OWN intent flag
        assert sources["github_issues"]["indexed"] is True, sources
        assert sources["github_documents"]["indexed"] is False, sources
        assert sources["github_issues"]["enabled"] is True, sources
        assert sources["github_documents"]["enabled"] is False, sources
        # the raw projection rides along, so nothing is hidden behind the tool's
        # own interpretation of the state
        assert out.get("onboarding") == state, out

    def test_manage_sources_disable_arm_lands_and_is_read_back(self, seeded,
                                                               sources_state):
        """The `action=` discriminator has more than one arm; `disable` writes an
        intent that `list` must then report — a shape-only check on `list`
        would not see a disabled write that went nowhere.

        The intent flag is pinned by NAME: a write that set `github_connected`
        (or the sibling's flag) would also switch the other source off and pass
        any test that only read `enabled` back.

        MEASURED: `enable` cannot be driven on this lane — it requires a
        connected GitHub account — so it is recorded in ARM_GAPS, not faked."""
        _state, writes = sources_state
        door, _s, _ = seeded
        status, off = door.call("tortoise_manage_sources",
                                {"action": "disable",
                                 "source": "github_documents"})
        assert status == 200
        assert off.get("status") == "disabled", off
        assert off.get("source") == "github_documents", off
        assert off.get("connection_untouched") is True, off
        assert writes == [{"docs_enabled": False}], writes
        status, listed = door.call("tortoise_manage_sources", {"action": "list"})
        assert status == 200
        assert listed["sources"]["github_documents"]["enabled"] is False, listed
        # the SIBLING keeps its own intent (#1924: one connection, per-source
        # flags) — the write above must not have touched it
        assert listed["sources"]["github_issues"]["enabled"] is True, listed

    def test_approve_merge_refuses_a_missing_candidate_by_name(self, seeded):
        """Nothing in the seed is a merge CANDIDATE, so the correct payload for an
        unknown id is the refusal naming it — the `candidate_id` arm is driven.

        The SUCCESS arm is not reachable here: `create_object` deduplicates on
        `canonical_name`, so two identical names return the SAME id and no
        ambiguity pair can be produced (measured). Recorded in ARM_GAPS rather
        than presented as a pass."""
        door, _s, _ = seeded
        status, out = door.call("tortoise_approve_merge",
                                {"candidate_id": "no-such-candidate",
                                 "action": "merge"})
        assert status == 200
        assert isinstance(out, dict) and "error" in out, out
        assert "no-such-candidate" in str(out["error"]), out


# ── the instrument's own denominator and refusals are MEASURED ──────────────
# #13036 review F1/F2/F4. `tools/surface_capstone_probe.py` is what produces the two
# headline numbers ("22/27 tools answered", "27/40 SDK methods answered"), so three
# things about it cannot be assertions in its own prose:
#   F1 — the 27-name DENOMINATOR (it was a hand-typed tuple, and the docstring claimed a
#        test bound it that did not exist — `git grep` found the name in the docstring
#        and nowhere else);
#   F2 — the three `http_policy=False` rows (a constant `False` decided them, so the row
#        read REFUSED whatever the door answered);
#   F4 — an SDK method that RETURNS `{"error": …}` (recorded as PASS, so "answered"
#        could not be separated from "errored").
# Each case below FAILS on the pre-fix code. The probe is imported lazily: it is written
# to run standalone and mutates `os.environ` at import, which this session must not keep.


def _probe_module():
    """The capstone probe module, imported with `os.environ` restored afterwards.

    `tools/surface_capstone_probe.py` defaults `TORTOISE_SECRET_PEPPER` and POPS
    `TORTOISE_DB_URI` at module import — correct for a standalone evidence generator
    that must never write to a shared graph, and wrong to hand to every test that runs
    after this one in the same process. The environment is therefore saved and restored
    around the FIRST import; `sys.modules` caches the module, so it can happen only once.
    """
    saved = dict(os.environ)
    try:
        from tools import surface_capstone_probe as probe
    finally:
        os.environ.clear()
        # ⛔ NOT `os.environ.update(saved)`: `update` is one of the retired SDK names, so
        # the privatisation sweep counts that call as an untyped-receiver residue row and
        # moves the `SWEEP_RESIDUE` pin (measured: this line alone took 11821 → 11822).
        # Restoring through item assignment is the same restore with no counted row.
        for key, value in saved.items():
            os.environ[key] = value
    return probe


class _StubDoor:
    """A tenant door that answers every call with ONE payload — no graph, no transport.

    Only the DOOR-facing verdict logic is under test here (the probe's own instrument is
    exercised by running it), so the responses are whatever the case needs and the seed
    is a dict of ids.
    """

    def __init__(self, payload):
        self.payload = payload
        self.calls: list[str] = []

    def call(self, name, arguments=None):
        self.calls.append(name)
        return 200, self.payload, 0.0


#: Only the ids `_tool_request` reads out of the probe's seed (no graph is opened).
_PROBE_SEED: dict = {
    "org": "org-1", "api_key": "key-1",
    "claim": "claim-1", "claim2": "claim-2", "calibrated": "calibrated-1",
    "subject": "subject-1", "object": "object-1", "operator": "operator-1",
    "source_url": "https://example.test/probe", "batch": "batch-1",
    "topic": "probe-topic", "topic_object": "topic-object-1",
    "topic_decision": "decision-1", "session": "session-1",
    # #15147 S9: `rank_options` ranks ONE decision's options, so the probe's seed
    # carries the id `write_question` returned (the capstone seed above mints it).
    "probe_decision": "probe-decision-1",
}


def test_the_approved_mcp_list_is_READ_from_the_documents_that_own_it():
    """F1: the denominator of "N/27" is READ from the approval record, not typed.

    `tools/mcp_surface_approval.py` parses the beta surface's **MCP twin** column and the
    canonical doc's #3540 amendment, then checks the names against the count BOTH docs
    state. Each assertion below is a separate DIMENSION of that parse, so a silent short
    read cannot pass as "27 names".
    """
    from tools.mcp_surface_approval import load_approved_tools, mcp_target_count

    names = load_approved_tools()
    count = mcp_target_count()
    assert len(names) == count, (
        f"the two approval documents state an MCP target of {count} but yield "
        f"{len(names)} name(s): {list(names)} — every 'answered N/27' figure would be "
        "measured against a denominator the documents do not state")
    assert len(names) == len(set(names)), f"a duplicated approved name: {list(names)}"
    assert "manage_sources" in names, (
        "the #3540 amendment's added tool is missing — the reader must take it from "
        "`canonical-mcp-tools.md`, not from the beta table (it is not on that table)")
    assert "rank_options" in names, (
        "the #15147 amendment's added tool is missing — the reader reads MCP-only additions "
        "from `canonical-mcp-tools.md`'s amendment prose (`merged list gains \`tortoise_x\``), "
        "which is where both of them are recorded")
    assert "graph_set_recording" in names, (
        "beta row 30's twin is `graph_set_recording (recording only)` and the trailing "
        "parenthetical must be dropped, not read as part of the name")
    assert "check_connection" in names, (
        "beta row 40 is inside the document's PLATFORM block and still carries an MCP twin")
    assert "write_knowledge_batch" not in names, (
        "beta row 13 is builder-only and has NO MCP twin — a reader that took every row "
        "name would inflate the denominator")
    assert "Tortoise" not in names and "close" not in names, (
        "the constructor and `close` have no MCP twin")
    assert "get_organisation_account" not in names, (
        "rows 28-39 are the tenancy block: SDK/REST only, NOT on the MCP (row 30 excepted)")


def test_the_approval_reader_REFUSES_a_document_that_moved_without_it(tmp_path):
    """F1's non-vacuity: the reader refuses instead of measuring a drifted denominator."""
    from tools.mcp_surface_approval import (
        BETA_DOC,
        CANONICAL_DOC,
        ApprovalUnreadable,
        load_approved_tools,
        mcp_target_count,
    )

    beta_text = BETA_DOC.read_text(encoding="utf-8")
    canonical_text = CANONICAL_DOC.read_text(encoding="utf-8")

    def _docs(tag, beta=None, canonical=None):
        b = tmp_path / f"{tag}-beta.md"
        c = tmp_path / f"{tag}-canonical.md"
        b.write_text(beta if beta is not None else beta_text, encoding="utf-8")
        c.write_text(canonical if canonical is not None else canonical_text, encoding="utf-8")
        return b, c

    # (a) a NAME added to the surface without the stated count moving
    b, c = _docs("extra-row", beta=beta_text
                 + "\n| 41 | `brand_new` | does a thing | `brand_new` | agent |\n")
    with pytest.raises(ApprovalUnreadable) as exc:
        load_approved_tools(beta=b, canonical=c)
    assert "yield" in str(exc.value), exc.value

    # (b) the two documents disagree about the count. ⛔ DERIVED, never a literal: this arm
    # used to `replace("**MCP: 27 tools**", …)`, which silently became a NO-OP when the
    # approved target moved to 28 — a red-arm that cannot manufacture the disagreement it
    # asserts is worse than no arm, because it reads as coverage. The count is read from the
    # same reader under test, and the mutation asserts it CHANGED the document.
    stated = mcp_target_count()
    moved = beta_text.replace(f"**MCP: {stated} tools**", f"**MCP: {stated + 1} tools**")
    assert moved != beta_text, (
        "the beta doc no longer states its MCP target in the `**MCP: N tools**` form this "
        f"arm mutates (it states {stated})")
    b, c = _docs("count-moved", beta=moved)
    with pytest.raises(ApprovalUnreadable) as exc:
        load_approved_tools(beta=b, canonical=c)
    assert "disagree" in str(exc.value), exc.value

    # (c) an unapproved record is not a target
    b, c = _docs("unapproved", canonical=canonical_text.replace(
        "approval_status: approved", "approval_status: pending"))
    with pytest.raises(ApprovalUnreadable) as exc:
        load_approved_tools(beta=b, canonical=c)
    assert "approval_status" in str(exc.value), exc.value


def test_an_http_excluded_row_is_only_REFUSED_when_the_door_actually_refused():
    """F2: the three `http_policy=False` rows are decided by the CODE, not a constant.

    Pre-fix, each of the three carried `lambda p: (False, "refused by the tenant door")`
    and the verdict was `elif approved in HTTP_EXCLUDED and not ok` — so `ok is False`
    always, and the row read REFUSED even if the door had served the tool and returned
    the seeded content. Mutant: set `refresh_confidence`'s registry row to
    `http_policy=True` and let it answer; before this pin nothing reddened.
    """
    probe = _probe_module()
    excluded = sorted(probe.HTTP_EXCLUDED)
    assert excluded, "no http_policy=False rows declared — this pin would measure nothing"

    # (1) the door SERVED the tool → the row must not claim a measured refusal
    served = {r.approved: r for r in probe.probe_tools(_StubDoor({"mean": 0.5}),
                                                       _PROBE_SEED)}
    for name in excluded:
        assert served[name].status == probe.FAIL, (
            f"`{name}` was recorded {served[name].status} although the tenant door "
            f"ANSWERED — the exclusion is no longer in force, so this row is not a "
            f"measured refusal: {served[name].note}")
        assert "did NOT refuse" in served[name].note, served[name].note

    # (2) the door refused with the transport's own -32004 → REFUSED, quoting that code
    refused = {r.approved: r for r in probe.probe_tools(
        _StubDoor({"jsonrpc": "2.0",
                   "error": {"code": -32004, "message": "not available over HTTP"}}),
        _PROBE_SEED)}
    for name in excluded:
        assert refused[name].status == probe.REFUSED, (
            f"`{name}`: the door returned -32004 and the row read "
            f"{refused[name].status} — the refusal IS this row's documented answer")
        assert "not available over HTTP" in refused[name].note, refused[name].note

    # (3) the code is what decides: another error code is NOT the exclusion refusal
    other = {r.approved: r for r in probe.probe_tools(
        _StubDoor({"jsonrpc": "2.0",
                   "error": {"code": -32602, "message": "invalid params"}}), _PROBE_SEED)}
    for name in excluded:
        assert other[name].status == probe.FAIL, (
            f"`{name}`: -32602 is not `http_policy=False` doing its job and must not be "
            f"recorded as the exclusion refusal ({other[name].status})")


def test_an_sdk_method_that_RETURNS_an_error_is_not_an_answer():
    """F4: `_measure` must separate "answered" from "returned an error"."""
    probe = _probe_module()

    status, _ms, shape, note = probe._measure(lambda: {"error": {"message": "boom"}})
    assert status == probe.REFUSED, (
        f"a returned error payload was recorded as {status} — 'N answered' would rise "
        f"as methods start failing: {note}")
    assert shape == "dict{error}" and "boom" in note, (shape, note)

    status, _ms, _shape, note = probe._measure(lambda: {"mean": 0.5})
    assert status == probe.PASS and note == "", (status, note)

    def _raises():
        raise ValueError("cannot run")

    status, _ms, shape, note = probe._measure(_raises)
    assert status == probe.FAIL, (status, note)
    assert shape == "exception" and "ValueError" in note, (shape, note)


# ── the two artifacts the numbers are published in, pinned to their generator ─────
# #14045 review F1/F2/F5. `probe-tables.md` and the evidence README carry the headline
# figures, and the tables file is REGENERATED by a documented command — so anything written
# into it by hand is deleted the next time someone follows that command, and anything the
# README types beside it can drift from the table it describes.
#   F1 — the provenance sha and the status legend were hand-written ABOVE a body the
#        generator owns, and the sha recorded (`917c2a70fa`) predated the fix beside it;
#   F2 — the README cited "rows 1–27" as answered while row 27 is the ARM GAP;
#   F5 — the `delete_knowledge` note claimed a read-back the probe never performed.
# Each case below FAILS on the pre-fix code.

_EVIDENCE = Path(__file__).resolve().parent.parent / "docs/evidence/11609-surface-capstone"


def test_the_markdown_generator_emits_its_own_provenance_and_legend():
    """F1: the preamble is GENERATED, so a regeneration cannot delete it.

    `probe-tables.md` is written WHOLE by `--markdown <this file>`, so the provenance and
    legend that used to be hand-written into its header were deleted by the very command
    the header told you to run. The sha is DERIVED now (`git rev-parse`), not typed.
    """
    probe = _probe_module()
    md = probe._render_markdown([], [], provenance="0123456789")
    preamble = md.split("\n## ")[0]
    assert md.startswith("# #13036 — surface probe tables (GENERATED, do not hand-edit)")
    assert "`uv run python tools/surface_capstone_probe.py --markdown <this file>`" in preamble
    assert "Generated at `0123456789`" in preamble, (
        "the generator does not record where the tables came from")
    for status in ("**PASS**", "**REFUSED**", "**MISSING**", "**ARM GAP**",
                   "**UNMEASURED**"):
        assert status in preamble, (
            f"the generator dropped `{status}` from the legend, so the next regeneration "
            "deletes it from the committed artifact")


def test_the_committed_tables_carry_exactly_this_generators_preamble():
    """F1's second half: regenerating must be IDEMPOTENT over the header.

    Only the one line a generated file cannot know — its own commit's sha — is
    normalised. Everything above the first `## ` must be byte-identical to a fresh
    render, so hand-editing the legend and losing it from the generator are both reds
    instead of surviving until the next regeneration.
    """
    probe = _probe_module()
    committed = (_EVIDENCE / "probe-tables.md").read_text(encoding="utf-8")
    want = probe._render_markdown([], [], provenance="<SHA>")
    normalised = re.sub(r"^Generated at `[^`]*`", "Generated at `<SHA>`", committed,
                        count=1, flags=re.MULTILINE)
    assert normalised.split("\n## ")[0] == want.split("\n## ")[0], (
        "the committed probe-tables.md preamble is not what the generator emits — "
        "regenerating would change or silently drop the provenance and the legend")


def _sdk_table_rows() -> list[tuple[int, str, str]]:
    """`(row, approved method, status)` for every row of the committed SDK table.

    The row numbers are `tortoise/__all__.py`'s order, which is what makes the README's
    citation checkable at all: it is derived here rather than trusted.
    """
    committed = (_EVIDENCE / "probe-tables.md").read_text(encoding="utf-8")
    section = committed.split("## Approved SDK methods", 1)[1].split("\n## ", 1)[0]
    rows: list[tuple[int, str, str]] = []
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not cells[0].isdigit():
            continue
        rows.append((int(cells[0]), cells[1].strip("`"), cells[2].strip("*")))
    return rows


def test_the_readme_cites_the_sdk_rows_the_table_actually_answers():
    """F2: the README said "rows 1–27", and row 27 is the ARM GAP.

    `approve_merge` (row 27) is recorded ARM GAP and `check_connection` (row 40) answered,
    so the answered set is rows 1–26 plus 40. Typing that into the README is the defect
    one level up, so the citation is DERIVED from the table here: a re-run that moves a
    row reds this instead of leaving the README asserting a set the table contradicts.
    """
    rows = _sdk_table_rows()
    assert len(rows) == 40, f"the SDK table has {len(rows)} rows, not 40"
    answered = [n for n, _name, status in rows if status == "PASS"]
    assert len(answered) == 27, (
        f"the table shows {len(answered)} answered SDK rows, and the README's '27' is "
        f"derived from this: {answered}")
    assert answered == [*range(1, 27), 40], (
        f"the answered SDK rows are {answered}, not 1–26 plus 40 — the README citation "
        "is derived from this set, so both move together")
    readme = (_EVIDENCE / "README.md").read_text(encoding="utf-8")
    line = next((ln for ln in readme.splitlines()
                 if ln.startswith("| answered in-process")), "")
    assert "rows **1–26 plus 40**" in line, line
    assert "1–27" not in line, (
        f"the README still cites rows 1–27, which includes the ARM GAP row: {line}")


class _ScriptedDoor:
    """A door that answers each tool name from ITS OWN queue.

    `_StubDoor` answers every name with one payload, which cannot express a branch that
    calls the SAME name more than once — and `delete_knowledge`'s follow-up drives
    `tortoise_delete` three times (alias preview, doomed preview, confirmed) and then
    reads the node back.
    """

    def __init__(self, script: dict[str, list], *, default=None):
        self._script = {name: list(vals) for name, vals in script.items()}
        self._default = default
        self.calls: list[tuple[str, dict | None]] = []

    def call(self, name, arguments=None):
        self.calls.append((name, arguments))
        queue = self._script.get(name)
        if not queue:
            return 200, self._default, 0.0
        return 200, (queue.pop(0) if len(queue) > 1 else queue[0]), 0.0


def test_delete_knowledge_verifies_the_read_back_its_note_claims():
    """F5: the note said "gone on read-back" and nothing read the node back.

    `deleted: true` is the DELETE CALL'S OWN RECEIPT, and a node that answers
    `deleted: true` while remaining readable is precisely the empty answer the probe
    exists to refuse. The row must fetch the doomed id again through the same live door
    and read PASS only when that read MISSES.
    """
    probe = _probe_module()
    preview = {"deleted": False, "preview": True, "confirmation": "tok-1",
               "id": "claim-1", "kind": "Point"}
    made = {"node": {"id": "doomed-1"}}
    confirmed = {"deleted": True, "id": "doomed-1"}

    def _door(readback):
        return _ScriptedDoor({
            "tortoise_delete": [preview, preview, confirmed],
            "tortoise_create_entity": [made],
            "tortoise_get_entity": [readback],
        }, default={})

    # (a) the re-read MISSES → the claim is true and the row answers PASS
    door = _door({})
    row = {r.approved: r for r in probe.probe_tools(door, _PROBE_SEED)}["delete_knowledge"]
    assert any(name == "tortoise_get_entity"
               and (args or {}).get("id") == "doomed-1" for name, args in door.calls), (
        "the row publishes a read-back and never read the node back: "
        f"{[n for n, _a in door.calls]}")
    assert row.status == probe.PASS, (row.status, row.note)
    assert "no longer serves" in row.note, row.note

    # (b) the node is STILL READABLE → `deleted: true` alone is not the claim
    door = _door({"id": "doomed-1", "content": "still here"})
    row = {r.approved: r for r in probe.probe_tools(door, _PROBE_SEED)}["delete_knowledge"]
    assert row.status == probe.FAIL, (
        "a node that answered `deleted: true` and is STILL readable was recorded "
        f"{row.status}: {row.note}")
    assert "STILL READABLE" in row.note, row.note

    # (c) a read that could not be PERFORMED is not an absence either
    door = _door({"error": "read failed"})
    row = {r.approved: r for r in probe.probe_tools(door, _PROBE_SEED)}["delete_knowledge"]
    assert row.status == probe.FAIL, (
        f"an error envelope was read as proof the node is gone: {row.note}")

    # (d) the follow-up may not MASK a FAIL the approved-name row recorded — the alias
    #     preview answers no `preview`/`confirmation`, so that row's own check fails and
    #     the (successful) confirm arm must not overwrite it
    door = _ScriptedDoor({
        "tortoise_delete": [{"id": "claim-1"}, preview, confirmed],
        "tortoise_create_entity": [made],
        "tortoise_get_entity": [{}],
    }, default={})
    row = {r.approved: r for r in probe.probe_tools(door, _PROBE_SEED)}["delete_knowledge"]
    assert row.status == probe.FAIL, (
        "the confirm arm upgraded a row the approved-name preview had already failed: "
        f"{row.note}")


def test_an_undeclared_error_is_a_FAIL_never_a_documented_refusal():
    """FINDING 3: any error payload used to become REFUSED, and REFUSED exits 0.

    `REFUSED` rows are `partial`, not `problems` (`main()` returns `1 if problems else 0`),
    so a broken approved tool was filed as "a documented refusal", kept its stale note and
    left the run's failure list. Mutant: make any approved tool return `{"error": …}`;
    pre-fix the row read REFUSED and the probe exited 0 on a broken approved tool.
    """
    probe = _probe_module()
    declared = sorted(probe.DECLARED_REFUSALS)
    assert declared, "no declared refusals — this pin would measure nothing"
    approved = set(probe.APPROVED_TOOLS) | set(probe.APPROVED_SDK)
    assert set(declared) <= approved, (
        "a declared refusal names something that is not an approved row: "
        f"{sorted(set(declared) - approved)}")

    errored = {r.approved: r
               for r in probe.probe_tools(
                   _StubDoor({"error": {"code": -32000, "message": "boom"}}), _PROBE_SEED)}

    # a NON-declared approved tool that errors is a FAIL, and the note says why
    undeclared = [n for n in probe.APPROVED_TOOLS
                  if n not in probe.DECLARED_REFUSALS and n not in probe.HTTP_EXCLUDED
                  and n not in probe.NO_LIVE_DOOR]
    assert undeclared, "no undeclared approved tool left — the pin would be vacuous"
    for name in undeclared:
        assert errored[name].status == probe.FAIL, (
            f"`{name}` returned an ERROR and was filed as {errored[name].status} — a "
            f"broken approved tool must not read as a documented refusal: "
            f"{errored[name].note}")
        assert "NO declaration" in errored[name].note, errored[name].note

    # a DECLARED refusal keeps its REFUSED status, quoting the record that declares it
    for name in declared:
        assert errored[name].status == probe.REFUSED, (name, errored[name].status)
        assert probe.DECLARED_REFUSALS[name][:40] in errored[name].note, errored[name].note

    # the SDK leg is held to the same rule, through the same pass
    rows = [probe.Row(approved="search_knowledge", door="TortoiseSDK.search_knowledge",
                      status=probe.REFUSED, note="returned an error"),
            probe.Row(approved=declared[0], door="TortoiseSDK", status=probe.REFUSED,
                      note="declared")]
    probe._demote_undeclared_refusals(rows)
    assert rows[0].status == probe.FAIL, (
        "an UNDECLARED SDK error stayed REFUSED — it would leave `problems` and the probe "
        "would exit 0 on a method that stopped answering")
    assert "no declaration" in rows[0].note, rows[0].note
    assert rows[1].status == probe.REFUSED, (
        "a DECLARED refusal was demoted — the declaration IS the row's answer")
