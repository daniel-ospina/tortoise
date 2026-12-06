"""#8482 — a wrap-envelope tool must not ship a payload its own schema forbids.

WHY THIS FILE EXISTS
--------------------
`tortoise_search` and `tortoise_expand_relationships` failed on the serving
build with::

    MCP error -32602: Structured content does not match the tool's output
    schema: data/result must be array

The issue could not identify the discriminator: `tortoise_check_structure`,
`tortoise_packs_list`, `tortoise_list_batches` and `tortoise_list_namespaces`
all return arrays and all WORKED. It is **not** "returns a list". It is whether
the underlying SDK call **RAISED**: `_safe` turns an exception into a dict, and
FastMCP's wrap envelope (`x-fastmcp-wrap-result`, built from a `-> list[dict]`
annotation) then carries `{"result": {"error": ...}}` where the advertised
schema requires an array. A conforming client validates `structuredContent`
against `outputSchema` and refuses the WHOLE call, so the SDK's real message is
destroyed and replaced by a schema complaint about a payload nobody can read.

These tests pin the properties the fix must have, in the order the issue asked
for them:

* the second factor is the RAISE, not the annotation (two tools, one
  annotation, different outcomes);
* the failure is delivered as an ERROR result a client accepts — no
  `structuredContent` at all — with the real message intact;
* a healthy wrap tool's envelope is byte-identical (the schema is NOT relaxed);
* an object-annotated tool's `_safe` error dict is UNCHANGED (the established
  contract, which works);
* an `anyOf` envelope is untouched — a dict `result` is VALID there. The only
  ADVERTISED union door was `tortoise_query` (ARCHIVED by #11609 lane P12 — the
  advertised union population is EMPTY at this head); `tortoise_delete_entity` was the
  second one until #11609 lane P6 retired it (#11609), and its retired name keeps the
  union schema on the #3883 shim, which the advertised registry the sweep walks does
  not carry;
* the second trigger of the same class — the wait-bound refusal, whose payload
  has no `result` key at all — is repaired too;
* the raw tool FUNCTION still returns the `_safe` error dict: the repair lives
  at the MCP wire seam, not in the SDK-facing contract.
"""
from __future__ import annotations

import contextlib
import gc
import json
from unittest import mock

import pytest
from fastmcp.tools import FunctionTool

from tortoise import mcp_server as ms

# ── Harness ───────────────────────────────────────────────────────────────

@pytest.fixture
def quiet(monkeypatch):
    """No analytics sink: these tests must not reach the network."""
    monkeypatch.setattr(ms, "_emit_mcp_tool_call_telemetry", lambda *a, **k: None)


@pytest.fixture
def stdio(monkeypatch):
    """A transport mode, so `_safe`'s fail-closed gate does not pre-empt the
    SDK call these tests are about (unset mode → the auth refusal)."""
    token = ms._transport_mode.set("http")
    yield
    ms._transport_mode.reset(token)


def _probe(name: str, fn):
    ms.mcp.add_tool(FunctionTool.from_function(fn, name=name, description=name))


def _drop(name: str) -> None:
    # Cleanup must never mask the assertion — hence the blanket suppression.
    with contextlib.suppress(Exception):
        ms.mcp.local_provider.remove_tool(name)


def _wire_payload(result) -> dict:
    """The exact JSON-RPC fields a client validates, as the TS SDK sees them.

    Mirrors `client.callToolStream`: when `structuredContent` is present it is
    validated against the advertised `outputSchema` REGARDLESS of `isError`;
    when it is absent, `isError` must be true or the client refuses the result
    as "has an output schema but did not return structured content".
    """
    return {"structuredContent": result.structured_content,
            "isError": result.is_error,
            "text": "".join(getattr(b, "text", "") for b in (result.content or ()))}


_DECLARED_TYPE_CHECKS = {"array": list, "object": dict, "string": str,
                        "boolean": bool}


def _schema_validates_against(payload, output_schema) -> bool:
    """The client's rule — for envelope rows AND for non-wrap rows.

    Two shapes reach a conforming client, and both are checked here:

    * a **wrap** tool ships ``{"result": …}`` (FastMCP's
      ``x-fastmcp-wrap-result`` envelope), so the declared contract is the
      schema's ``properties.result``;
    * a **non-wrap** tool ships its result ITSELF as ``structuredContent``
      (no ``result`` property), so the declared top-level ``type`` IS the
      contract. The sweep used to return ``True`` unconditionally for these
      rows — a tautology for the 69 object-annotated tools, which the
      sweep's own prose claimed were validated.

    ⚠️ SCOPE, stated rather than implied: only a *declared* type is checked.
    A union row (``anyOf``), a schema that declares no top-level ``type``,
    and violations of nested ``items``/``properties`` rules are accepted by
    construction — this helper is the envelope guard's mirror, not a general
    JSON-Schema validator.
    """
    structured = payload["structuredContent"]
    if structured is None:
        return payload["isError"]          # absent payload is allowed on an error
    if not output_schema:
        # No advertised schema → a conforming client has no validator for this
        # tool and cannot refuse the payload. Several registry tools are in
        # this form, so the sweep must not read it as a violation.
        return True
    prop = (output_schema.get("properties") or {}).get("result")
    if prop is None:
        # Non-wrap tool: the payload IS the value the client validates, so its
        # declared top-level type is the whole contract.
        declared = output_schema.get("type")
        if not isinstance(declared, str):
            return True                    # undeclared: not our call
        expected = _DECLARED_TYPE_CHECKS.get(declared)
        return expected is None or isinstance(structured, expected)
    declared = prop.get("type") if isinstance(prop, dict) else None
    if not isinstance(declared, str):
        return True                        # anyOf / undeclared: not our call
    expected = _DECLARED_TYPE_CHECKS.get(declared)
    return expected is None or isinstance(structured.get("result"), expected)


async def _registered_schema(name: str):
    return (await ms.mcp.get_tool(name)).output_schema


def _envelope_result_type(schema: dict) -> str | None:
    """The JSON-schema `type` an envelope declares for its `result` key.

    A guard-LOCAL classifier (moved out of the production module: the seam
    reads the same contract through ``_violates_wrap_envelope``, and a
    production function with no production caller was flagged in review). It
    buckets the sweep into typed vs union from the schema the sweep already
    fetched. A union envelope declares `anyOf` (or nothing) and returns None.
    """
    prop = (schema.get("properties") or {}).get("result") or {}
    declared = prop.get("type") if isinstance(prop, dict) else None
    return declared if isinstance(declared, str) else None


# ── The second factor: the RAISE, not the annotation ──────────────────────

@pytest.mark.asyncio
async def test_two_tools_one_annotation_the_raise_is_the_discriminator(quiet):
    """The exact confusion the issue could not resolve.

    `_healthy` and `_failing` carry the SAME `-> list[dict]` annotation and the
    same advertised schema. Only the one whose body RAISES (i.e. whose `_safe`
    result is a dict) produced -32602 — so the discriminator is the failure,
    never the shape of the declared return.
    """
    def _healthy() -> list[dict]:
        return [{"id": "p1"}]

    def _failing() -> list[dict]:
        return ms._SafeError({"error": "Type mismatch: expected Null or "
                                       "VectorF32 but was List"})

    _probe("_8482_healthy", _healthy)
    _probe("_8482_failing", _failing)
    try:
        ok = await ms.mcp.call_tool("_8482_healthy", {})
        bad = await ms.mcp.call_tool("_8482_failing", {})

        assert ok.structured_content == {"result": [{"id": "p1"}]}
        assert ok.is_error is False

        assert bad.is_error is True, "the client must be told this failed"
        assert bad.structured_content is None, (
            "the invalid envelope must not reach the wire: a client validates "
            "structuredContent even when isError is true")
        assert "VectorF32" in _wire_payload(bad)["text"], (
            "the SDK's real message must survive — that is the whole point")

        bad_schema = await _registered_schema("_8482_failing")
        assert _schema_validates_against(_wire_payload(bad), bad_schema), (
            "the repaired result must be one the client ACCEPTS")
    finally:
        _drop("_8482_healthy")
        _drop("_8482_failing")


@pytest.mark.asyncio
async def test_the_envelope_is_untouched_when_the_tool_succeeds(quiet):
    """No schema relaxation: a healthy wrap tool's payload is byte-identical."""
    def _two() -> list[dict]:
        return [{"id": "a"}, {"id": "b"}]

    _probe("_8482_two", _two)
    try:
        result = await ms.mcp.call_tool("_8482_two", {})
    finally:
        _drop("_8482_two")
    assert result.structured_content == {"result": [{"id": "a"}, {"id": "b"}]}
    assert result.is_error is False


@pytest.mark.asyncio
async def test_an_object_tool_keeps_its_structured_error(quiet):
    """The established `_safe` PAYLOAD contract for dict-returning tools WORKS
    (the advertised schema is an object), so #8482 must not drop it.

    ⚠️ The VERDICT assertion in this test was REVERSED by #11153, deliberately and
    in one place so the change is findable: this test used to assert
    `is_error is False` here. That verdict is what made a refused write read as a
    success — `_safe` answers a quota/auth/transport failure with a dict, a
    dict-annotated tool's dict is schema-valid, and the client was therefore told
    the call SUCCEEDED. #8482's own reasoning ("keep the payload readable, move the
    failure to the channel MCP has for it") always pointed at `is_error`; it stopped
    one field short for these tools. The PAYLOAD half of the assertion is unchanged
    and still pins exactly what #8482 fixed.
    """
    def _mapping() -> dict:
        return ms._SafeError({"error": "boom"})

    _probe("_8482_mapping", _mapping)
    try:
        result = await ms.mcp.call_tool("_8482_mapping", {})
    finally:
        _drop("_8482_mapping")
    assert result.structured_content == {"error": "boom"}, (
        "a schema-VALID error payload must not be dropped — #8482 drops only the "
        "envelope its own schema forbids")
    assert result.is_error is True, (
        "a refused call reported `isError: false` — the false PASS #11153 is about "
        "(this assertion was `is False` before #11153; see the docstring)")


@pytest.mark.asyncio
async def test_an_anyof_envelope_is_left_alone(quiet):
    """`tortoise_query` advertised `anyOf`, where a dict `result` is VALID — repairing
    it would have broken a working surface. It was the only advertised union door until
    #11609 lane P12 ARCHIVED it, so the advertised union population is EMPTY at this
    head: `tortoise_delete_entity`, the other one when this probe was written, retired in
    #11609 lane P6 and now lives on the #3883 shim, outside the swept population."""
    def _union() -> list[dict] | dict:
        return {"error": "page must be >= 1 (1-based), got 0"}

    _probe("_8482_union", _union)
    try:
        result = await ms.mcp.call_tool("_8482_union", {})
    finally:
        _drop("_8482_union")
    # The envelope is kept EXACTLY as FastMCP built it — a dict `result` is one
    # of the types this schema admits.
    assert result.structured_content == {
        "result": {"error": "page must be >= 1 (1-based), got 0"}}
    assert result.is_error is False


# ── The second trigger: the wait-bound refusal ────────────────────────────

@pytest.mark.asyncio
async def test_the_wait_bound_refusal_is_repaired_for_a_wrap_tool(quiet,
                                                                 monkeypatch):
    """Same class, second producer: the refusal payload is `{"error": {...}}`
    with no `result` key, which a wrap schema rejects just as hard. It must
    still carry its wait-bound marker so the timeout classification is not
    lost, and the retry delay it advertises must still be READABLE."""
    from tortoise.mcp_auth import (
        _TRANSPORT_WAIT_BOUND_MESSAGE,
        _TRANSPORT_WAIT_RETRY_AFTER_S,
        ERR_TIMEOUT,
    )

    refusal = ms.ToolResult(
        content=_TRANSPORT_WAIT_BOUND_MESSAGE,
        structured_content={"error": {"code": ERR_TIMEOUT,
                                      "message": _TRANSPORT_WAIT_BOUND_MESSAGE,
                                      "data": {"retry_after":
                                               _TRANSPORT_WAIT_RETRY_AFTER_S}}},
        meta={ms._WAIT_BOUND_META_KEY: True},
        is_error=True,
    )

    async def _refuse(*a, **k):
        return refusal

    monkeypatch.setattr(ms, "_await_under_mcp_wait_bound", _refuse)
    result = await ms.mcp.call_tool("tortoise_search", {"query": "q"})
    assert result.is_error is True
    assert result.structured_content is None
    assert _TRANSPORT_WAIT_BOUND_MESSAGE in _wire_payload(result)["text"]
    assert result.meta[ms._WAIT_BOUND_META_KEY] is True, (
        "dropping the envelope must not drop the wait-bound marker — it is "
        "what classifies the call as a timeout rather than a failure")
    # The refusal's prose is digit-free BY DESIGN (`mcp_auth`: the advertised
    # delay has exactly one source, and that source is this payload), so a
    # repair that dropped it would tell the caller to wait for a delay it never
    # advertises. It must be re-homed where the client still reads it.
    rehomed = result.meta[ms._SCHEMA_ERROR_META_KEY]
    assert rehomed["code"] == ERR_TIMEOUT
    assert rehomed["data"]["retry_after"] == _TRANSPORT_WAIT_RETRY_AFTER_S
    # `fastmcp.wrap_result` described a payload that is no longer there.
    assert "fastmcp" not in (result.meta or {})


# ── The real tool, and the contract the repair must NOT change ────────────

@pytest.mark.asyncio
async def test_the_real_search_tool_is_repaired_when_its_sdk_raises(quiet,
                                                                    stdio):
    """End-to-end on the tool the issue named. The SDK raise is what the issue's
    reproduction hit (`Query timed out` / the #8316 `List` type mismatch); the
    seam must translate it into an error the client can READ."""
    class _RaisingSDK:
        def _tortoise_fts_query(self, *a, **kw):
            raise RuntimeError(
                "Type mismatch: expected Null or VectorF32 but was List")

    with mock.patch.object(ms, "_get_org_sdk", _RaisingSDK):
        result = await ms.mcp.call_tool("tortoise_search",
                                        {"query": "positioning", "limit": 10})
    assert result.is_error is True
    assert result.structured_content is None
    assert "VectorF32" in _wire_payload(result)["text"]
    assert _schema_validates_against(
        _wire_payload(result),
        await _registered_schema("tortoise_search"))


def test_the_raw_tool_function_still_returns_the_safe_error_dict(quiet, stdio):
    """The repair is a WIRE-seam repair. `_safe`'s function-level contract —
    an error dict, not an exception — is unchanged (`test_mcp_server.py` relies
    on it), so the MCP fix cannot silently become an SDK-facing one."""
    class _RaisingSDK:
        def _tortoise_fts_query(self, *a, **kw):
            raise RuntimeError("boom")

    with mock.patch.object(ms, "_get_org_sdk", _RaisingSDK):
        raw = ms.tortoise_search("positioning")
    assert isinstance(raw, ms._SafeError)
    assert raw["error"] == "boom"


# ── The surface guard: EVERY registry tool, not the two the issue named ───

@pytest.mark.asyncio
async def test_no_registry_tool_can_deliver_a_payload_its_schema_rejects(
        quiet, monkeypatch):
    """The class guard, over EVERY registry tool — the #8482 invariant.

    The issue could only name two tools and explicitly asked for a repo-wide
    sweep of declared-vs-returned shape. A refusal is forced for EVERY registry
    tool at the dispatch seam (so no per-tool arguments are needed) and the
    result a conforming client would receive is checked against the tool's OWN
    advertised schema. Before the fix every array-envelope tool failed this;
    after it, none can.

    It also pins the retry signal across the whole surface: the wait-bound
    refusal's delay must be findable whichever channel the schema permits
    (structured payload for an object tool, the re-homed `_meta` for a wrap
    tool). A repair that made a call legible but dropped the delay would fail
    here for every typed tool at once.
    """
    from tortoise.mcp_auth import _TRANSPORT_WAIT_BOUND_MESSAGE, ERR_TIMEOUT
    from tortoise.tool_registry import TOOL_REGISTRY

    retry_after = 5
    refusal = ms.ToolResult(
        content=_TRANSPORT_WAIT_BOUND_MESSAGE,
        structured_content={"error": {"code": ERR_TIMEOUT,
                                      "message": _TRANSPORT_WAIT_BOUND_MESSAGE,
                                      "data": {"retry_after": retry_after}}},
        meta={ms._WAIT_BOUND_META_KEY: True},
        is_error=True,
    )

    async def _refuse(*a, **k):
        return refusal

    monkeypatch.setattr(ms, "_await_under_mcp_wait_bound", _refuse)

    repaired = delivered = 0
    for entry in TOOL_REGISTRY:
        schema = await _registered_schema(entry.name)
        result = await ms.mcp.call_tool(entry.name, {})
        wire = _wire_payload(result)
        assert result.is_error is True, entry.name
        assert _schema_validates_against(wire, schema), (
            f"{entry.name}: a conforming client would reject this payload "
            "against the schema the tool itself advertises")
        if isinstance(schema, dict) and schema.get("x-fastmcp-wrap-result"):
            repaired += 1
            assert wire["structuredContent"] is None, entry.name
        else:
            delivered += 1
        assert _TRANSPORT_WAIT_BOUND_MESSAGE in wire["text"], entry.name
        # The retry delay, on whichever channel this tool's schema permits.
        carried = (getattr(result, "meta", None) or {}).get(
            ms._SCHEMA_ERROR_META_KEY) or (wire["structuredContent"] or {}).get(
                "error") or {}
        assert carried.get("data", {}).get("retry_after") == retry_after, (
            f"{entry.name}: the refusal tells the caller to wait for an "
            "advertised delay — that delay must survive the repair")

    # Shrinkage is the dangerous direction: the sweep must keep measuring the
    # surface it was written for. Growth (a new envelope tool) is fine and is
    # covered by the loop itself.
    #
    # The COVERAGE pin is exact and it is the invariant that matters: both arms
    # are tallied by the loop, so a row the loop skipped (an early `continue`, a
    # name it failed to resolve) shows up here as a shortfall. That is strictly
    # stronger than a count floor for the property this file guards.
    assert repaired + delivered == len(TOOL_REGISTRY), (
        f"the sweep measured {repaired + delivered} of {len(TOOL_REGISTRY)} "
        f"registry tools ({repaired} wrap + {delivered} object) — a skipped row "
        "is a row this guard would pass without measuring")
    # …and both arms stay LIVE, or half this file is dead code.
    # ⛔ #11609 lane P12 ARCHIVED `tortoise_query` — the LAST ADVERTISED tool with a typed
    # (`x-fastmcp-wrap-result`) return — so the advertised sweep now measures 0 wrap + 28
    # object, and `repaired >= 1` would red on a RECORDED REMOVAL rather than on a defect
    # (the direction this file's own doctrine says is not a defect: an owner-approved
    # shrink toward the 27-tool target). The BRANCH above must still be live or it is dead
    # code, so liveness is asserted over the population that still carries an envelope: a
    # RETIRED name is served through the warning shim (#3883) and keeps the door's own
    # envelope, which is the same population the sibling
    # `test_every_wrap_envelope_tool_cannot_satisfy_a_failed_payload` measures its typed
    # floor over. Both halves are asserted, so neither arm can go quietly dead.
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY

    wrap_carriers = []
    for entry in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY):
        schema = await _registered_schema(entry.name)
        if isinstance(schema, dict) and schema.get("x-fastmcp-wrap-result"):
            wrap_carriers.append(entry.name)
    assert delivered >= 1 and wrap_carriers, (
        f"sweep saw {repaired} wrap + {delivered} object ADVERTISED tools and "
        f"{len(wrap_carriers)} wrap-envelope carriers across BOTH registries — an arm "
        "of this guard measures nothing")
    # The WRAP population is where #8482 lives, so it never shrinks below the
    # baseline it was measured at.
    #
    # The OBJECT floor is deliberately NOT a count. It was `>= 60` against a
    # measured 71, and #4282 then moved the sweep from 11 + 71 (82 tools) to
    # 13 + 59 (72 tools) by absorbing four names into `graph_overview` and
    # retiring a fifth — an OWNER-APPROVED shrink toward the 27-tool target in
    # `docs/product/canonical-mcp-tools.md`, with no defect in it. A count floor
    # therefore reds on a recorded decision, and accidental surface shrinkage is
    # already the canonical gate's verdict (`tools/surface-guard.py` against the
    # frozen baseline, plus `config/surface-manifest.yml`) — not this file's.
    # ⛔ 11 -> 10 on 2026-11-21 (#11609 lane P7). The door that LEFT this population is
    # `tortoise_list_graphs`: it carried the array wrap envelope
    # (`x-fastmcp-wrap-result`, `{items: string, type: array}`) and P7 retired it forward
    # into `tortoise_graph_overview(section="graphs")`, whose schema declares no
    # envelope at all. Its #3883 shim still answers and STILL carries the wrap schema,
    # but a shim is not advertised and this sweep reads the advertised registry — the
    # same distinction the `unions` floor below records for the retired `anyOf` door.
    # ⛔ NOT the linking verb: `tortoise_create_edge` and `tortoise_create_operator`
    # never carried a wrap envelope (both are `additionalProperties: true, type: object`
    # doors), and `tortoise_link_entities` that replaced them is object-shaped too — so
    # the linking-verb swap moved neither term. Measured both ways at the merge: the
    # sweep reports 10 wrap-envelope tools, and a set-diff of the pre-P7 population has
    # exactly one line, `tortoise_list_graphs`. The floor moves to the MEASUREMENT
    # (11 -> 10), which is the same re-cut shape the `unions` floor took for P6 — a floor
    # left one above the measurement is a red on a recorded decision, and a floor
    # lowered WITHOUT the measurement is the drift this file exists to catch.
    # ⛔ 10 -> 1 on 2026-11-25 (#11609 lane P11), and the move IS that lane's point: the
    # nine remaining array-wrapped doors retired forward, so the only wrap-envelope tool
    # left in the advertised registry is `tortoise_query` (the `anyOf` union). What they
    # were held for did not leave with them — the ARRAY envelope moved to the CONTAINERS,
    # which now build it by hand (`_row_section_envelope`) and are measured on the wire by
    # `tests/test_11609_read_containers.py::TestTheContainersCarryTheEnvelope`.
    # ⛔ 1 -> 0 on 2026-12-01 (#11609 lane P12): `tortoise_query` itself was **ARCHIVED**,
    # and an archive is the one removal that leaves NO shim — it is in neither registry —
    # so the ADVERTISED wrap population is empty at this head by measurement, not by
    # defect. A floor written as `repaired >= 0` would be inert (the class this file
    # exists to catch), so the liveness of the wrap arm moved DOWN to the population that
    # still carries an envelope: a RETIRED name keeps its own schema and is served through
    # the #3883 shim, and the assertion below measures that population beside the object
    # arm. The object arm is what keeps this loop's per-tool coverage real here.
    assert delivered >= 1, (
        f"sweep saw {repaired} wrap + {delivered} object tools — the OBJECT arm (the one "
        "this advertised sweep can still measure) is empty, so the per-tool loop above "
        "proves nothing")


def test_the_sweep_helper_can_reject_a_non_wrap_payload():
    """Non-vacuity pin for the NON-wrap rows of the sweep.

    The helper used to return ``True`` for every schema with no declared
    ``result`` property, so no object-annotated row could ever fail it — even
    though the sweep's prose claimed those rows were validated against their
    own schema. A non-wrap tool's payload IS the value the client validates,
    so its declared top-level type is now checked. This pins that the check
    can fail: a LIST is not an ``object``.
    """
    schema = {"type": "object", "additionalProperties": True}
    accepted = {"structuredContent": {"status": "ok"}, "isError": False,
                "text": ""}
    assert _schema_validates_against(accepted, schema) is True
    # The exact tautology first: a DICT payload against a non-object top-level
    # type. Pre-fix the helper had no `result` property to read and returned
    # True here; it must now refuse.
    assert _schema_validates_against(
        {"structuredContent": {"status": "ok"}, "isError": False,
         "text": ""}, {"type": "array"}) is False
    # And the realistic shape the claim names: a list is not an `object`.
    refused = {"structuredContent": ["not", "an", "object"],
               "isError": False, "text": ""}
    assert _schema_validates_against(refused, schema) is False, (
        "the helper must be able to reject a payload a conforming client "
        "would refuse against the tool's own declared top-level type")


@pytest.mark.asyncio
async def test_a_safe_failure_is_repaired_without_rehoming_meta(quiet, stdio):
    """The RECORDED contract for a `_safe` failure: no `_meta.tortoise_error`.

    `_safe` returns a MAPPING with machine-readable fields (``code``,
    ``violations``, ``batch_id``), but inside a wrap envelope that mapping sits
    under ``result``, not at the payload's top level — and the re-home reads
    ``payload["error"]``. So the mapping is NOT re-homed on ``_meta``; it is
    dropped from ``structured_content`` and survives VERBATIM as the JSON text
    in ``content``. `config/surface-manifest.yml` records exactly this, so it
    is pinned here rather than left asserted only in prose.
    """
    code = ms.ERR_QUOTA

    def _quota() -> list[dict]:
        return ms._SafeError({"error": "quota exceeded", "code": code})

    _probe("_8482_quota", _quota)
    try:
        result = await ms.mcp.call_tool("_8482_quota", {})
    finally:
        _drop("_8482_quota")

    assert result.is_error is True
    assert result.structured_content is None
    assert ms._SCHEMA_ERROR_META_KEY not in (result.meta or {}), (
        "a `_safe` failure must not claim the `_meta` re-home the manifest "
        "scopes to the transport wait-bound refusal alone")
    text = _wire_payload(result)["text"]
    assert "quota exceeded" in text and str(code) in text, (
        "the `_safe` mapping must survive verbatim in `content` — that is the "
        "channel the record points a reader at")


@pytest.mark.asyncio
async def test_a_wrapped_scalar_is_repaired_too():
    """A wrap envelope whose `result` is a SCALAR is the same escape.

    `_safe` returns the SDK value unchanged on success, so a tool whose SDK
    answers with the wrong shape (the non-exception sibling of the raise this
    issue is about) ships `{"result": <scalar>}` — admitted by neither an
    array nor a union envelope, and refused by the client just as hard. The
    pre-filter must schedule the schema read for it; a dict-only pre-filter
    would have let it through.
    """
    def _scalar() -> list[dict]:
        return "boom"  # type: ignore[return-value]

    _probe("_8482_scalar", _scalar)
    try:
        result = await ms.mcp.call_tool("_8482_scalar", {})
        schema = await _registered_schema("_8482_scalar")
    finally:
        _drop("_8482_scalar")
    assert result.is_error is True
    assert result.structured_content is None
    assert _schema_validates_against(_wire_payload(result), schema)


@pytest.mark.asyncio
async def test_a_repaired_failure_is_not_recorded_as_ok(monkeypatch, stdio):
    """The wire and the scorecard must agree about the same call.

    The repair PROVES the dispatch failed and tells the client so
    (`is_error`), so leaving the `mcp_tool_call` row `ok` would re-create the
    exact "a failure that reads as a success" defect this issue is about — and
    it would be newly *created* by the repair rather than merely inherited
    (#8135 owns the general `_SafeError` case).
    """
    events: list[dict] = []
    monkeypatch.setattr(
        ms, "_emit_mcp_tool_call_telemetry",
        lambda org, name, status, latency, kind, count=None:
        events.append({"status": status, "error_kind": kind}))

    class _RaisingSDK:
        def _tortoise_fts_query(self, *a, **kw):
            raise RuntimeError("boom")

    with mock.patch.object(ms, "_get_org_sdk", _RaisingSDK):
        result = await ms.mcp.call_tool("tortoise_search", {"query": "q"})
    assert result.is_error is True
    assert events and events[0]["status"] == "exec_error"
    assert events[0]["error_kind"] == "safe_error"


@pytest.mark.asyncio
async def test_every_wrap_envelope_tool_cannot_satisfy_a_failed_payload():
    """The CLASS guard: every wrap-envelope tool, not the two the issue named.

    #8482 asked for a repo-wide sweep of declared-vs-returned shape. This walks
    the REAL registry and asserts the seam RECOGNISES both failure shapes for
    every tool FastMCP gave an envelope — and that a `result` a UNION envelope
    legitimately admits is left alone. Had this existed, it would have caught
    the defect for all 13 affected tools at once instead of two.
    """
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

    #: A `result` the declared schema ACCEPTS, built FROM that schema (its own
    #: `type`, and for an array its `items.type`) rather than hardcoded: a fixed
    #: `[{"id": "p1"}]` is NOT valid for, say, `tortoise_list_graphs`
    #: (`items: {type: string}`), so a "must pass untouched" assertion against it
    #: would be about a payload that is not a success shape at all.
    def _accepted(prop):
        kind = prop.get("type")
        if kind != "array":
            return {"object": {"id": "p1"}, "string": "s", "boolean": True,
                    "number": 1.0, "integer": 1}.get(kind)
        element = {"string": "s", "object": {"id": "p1"}, "number": 1.0,
                   "integer": 1, "boolean": True}.get(
                       (prop.get("items") or {}).get("type"))
        return [] if element is None else [element]

    #: (1) `_safe`'s error dict lands INSIDE the envelope.
    _SAFE_FAILURE = {"result": {"error": "boom"}}
    #: (2) the wait-bound refusal carries no `result` at all — and `result` is
    #: REQUIRED, so this one is unreadable even to a union envelope.
    _WAIT_BOUND = {"error": {"code": -32001, "message": "x", "data": {}}}

    typed = unions = 0
    # ⛔ THE POPULATION IS BOTH REGISTRIES. Sweeping only `TOOL_REGISTRY` left this leg
    # with NOTHING to measure after #11609 lane P11 retired the last nine array-wrapped
    # doors: `typed` was 0, so `assert typed >= 0` could not fail under any edit and the
    # typed branch below (the `_SAFE_FAILURE`-admitted arm) ran for ZERO tools while the
    # floor message still claimed to guard shrinkage. A retired name is still SERVED —
    # through the warning shim (#3883) — and still advertises the door's own
    # `x-fastmcp-wrap-result` envelope, so `_registered_schema` resolves it via
    # `get_tool` and the repair is still asserted on the wire for it. Including them is
    # what keeps this a measurement rather than a formality (review finding, #14645).
    for entry in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY):
        schema = await _registered_schema(entry.name)
        if not isinstance(schema, dict) or not schema.get("x-fastmcp-wrap-result"):
            continue
        assert ms._violates_wrap_envelope(schema, _WAIT_BOUND), (
            f"{entry.name}: a payload with no `result` is invalid against an "
            "envelope that requires one")
        kind = _envelope_result_type(schema)
        if kind is None:
            unions += 1
            assert not ms._violates_wrap_envelope(schema, _SAFE_FAILURE), (
                f"{entry.name}: a UNION envelope admits a dict `result` — "
                "repairing it would break a working surface")
            continue
        typed += 1
        assert ms._violates_wrap_envelope(schema, _SAFE_FAILURE), entry.name
        assert not ms._violates_wrap_envelope(
            schema, {"result": _accepted(
                (schema.get("properties") or {}).get("result") or {})}), (
            f"{entry.name}: a successful `{kind}` payload must pass untouched")
        assert not ms._violates_wrap_envelope(schema, None), (
            f"{entry.name}: FastMCP's own no-payload form is out of scope")
    # Shrinkage is the dangerous direction — the sweep must keep measuring the
    # surface it was written for. Growth (a new envelope tool) is fine and is
    # covered by the loop itself.
    # ⛔ THE POPULATION IS BOTH REGISTRIES, AND THAT IS WHAT MAKES THESE FLOORS REAL.
    # Sweeping `TOOL_REGISTRY` alone measured 0 typed + 1 union after #11609 lane P11
    # retired the last array-wrapped ADVERTISED doors — and `assert typed >= 0` cannot
    # fail, so that half of the guard was inert while its message still claimed to guard
    # shrinkage. A retired name is still SERVED through the warning shim (#3883) and still
    # advertises the door's own `x-fastmcp-wrap-result` envelope, so `_registered_schema`
    # resolves it through `get_tool` and the wire repair is still asserted for it. Adding
    # those 16 rows back is what keeps this a MEASUREMENT (review finding, #14645).
    #
    # The floors are NAMED and interpolated so the failure text cannot drift away
    # from them. Restating them as literals in the message is a second copy of the
    # floor, and the copy is what goes stale — this message still claimed "10 + 2"
    # long after a retirement took `unions` to 1, which steered the next operator to a
    # population that no longer existed (review finding, #13648).
    # History, kept because a floor that moves without its reason is indistinguishable
    # from a gate quietly widened to pass: `typed` 10 -> 9 (P7 retired
    # `tortoise_list_graphs` from the ADVERTISED registry) and 9 -> 0 when P11 retired the
    # remaining nine array-wrapped doors. At that point the advertised half of the sweep
    # measured nothing — which is why the population, not the number, was the defect. On
    # `TOOL_REGISTRY + RETIRED_TOOL_REGISTRY` the same sweep measured 16 typed + 2 unions
    # at that head, and those were the floors.
    # ⛔ `floor_unions` 2 -> 1 (#11609 lane P12): archiving `tortoise_query` took the ONE
    # union envelope that was still ADVERTISED out of BOTH registries — the exact case the
    # message below names, so the floor moves in the same change and the reason is here
    # rather than inferred from a smaller number. The typed floor was UNMOVED at THAT
    # change: it removed a union carrier, not a typed one, and a floor that drifts down with
    # the population it guards stops being a floor.
    # ⛔ `floor_typed` 16 -> 15 (the `mcp-server-stack` bump, `fastmcp` 3.4.6 -> 4.2.6,
    # #15311). This is a MEASUREMENT move, not a retirement — nothing left either registry.
    # 3.4.6 wrapped the RETIRED `tortoise_get_governance` (`-> list`: a bare annotation whose
    # item type is unknown) and this sweep counted it as a typed array envelope. 4.2.6 emits
    # NO output schema at all for a bare `list` (`get_tool(...).output_schema is None`), so
    # that door dropped out of the population while staying in the registry. Measured on ONE
    # tree, only the library differing:
    #     fastmcp 3.4.6 -> 16 typed + 1 union   (`tortoise_get_governance` IS the 16th)
    #     fastmcp 4.2.6 -> 15 typed + 1 union   (its `output_schema` is `None`)
    # So 15 was that head's real population and the guard still ran over the other fifteen
    # doors; the one that left was not UNGUARDED — it advertises no schema, so no payload can
    # violate one, which is why the floor followed rather than the #8482 repair being
    # re-anchored to a door that has no envelope left to check.
    # ⛔ Both causes reported for this red BEFORE the measurement above were false and must
    # not be re-derived from #15384: `tortoise_ingest` was never a carrier (its handler is
    # `-> dict`, so it never had a wrap envelope), and "16 was never a measurement on any
    # tree" is falsified by the 3.4.6 row.
    # ⛔ `floor_typed` 15 -> 16 (#15394): the door is RE-ANCHORED rather than the floor left
    # where the bump put it. `tortoise_get_governance` is now annotated `-> list[dict]` — a
    # PARAMETRIZED annotation, which 4.2.6 DOES derive a schema from. ⛔ It was NOT
    # `list[dict]` before this change: it has carried a bare `-> list` since its introduction
    # (#7310), which 3.4.6 wrapped and 4.2.6 does not, so this IMPROVES the annotation rather
    # than restoring an earlier one — do not "restore" the bare `list` from this note. With a
    # parametrized annotation it is the 16th typed carrier, and the floor returns to its
    # pre-#15311 VALUE in this change — which is exactly the rule the paragraph above states,
    # since a floor that stays below the population it guards stops being a floor.
    # Re-measured at this head, unedited sweep over `TOOL_REGISTRY + RETIRED_TOOL_REGISTRY`:
    # `typed` 16 (`tortoise_get_governance` among them, `array`) + `unions` 1. The 15 was the
    # BARE-`-> list` tree's population, not this one; had it stayed, `16 >= 15` would have
    # passed and the guard would have permanently tolerated the loss of one envelope carrier.
    floor_typed, floor_unions = 16, 1
    assert typed >= floor_typed and unions >= floor_unions, (
        f"sweep found {typed} typed + {unions} union envelopes; the floors are "
        f"{floor_typed} + {floor_unions}, each sitting ON its measured value over "
        "`TOOL_REGISTRY + RETIRED_TOOL_REGISTRY` (a retired name is served through the "
        "warning shim and still carries its envelope). The advertised-only sweep measured "
        "0 + 1 after #11609 P11, which made the typed leg unfalsifiable; a retirement that "
        "takes one of these names out of BOTH registries must move this floor in the same "
        "change. Shrinkage is what this floor guards, so it follows a deliberate "
        "removal; growth is covered by the loop itself.")


@pytest.mark.asyncio
async def test_the_named_read_path_siblings(quiet, stdio):
    """The siblings the issue named — and the one it asked about that is fine.

    `tortoise_search` and `tortoise_expand_relationships` carry an ARRAY
    envelope and are repaired. `tortoise_recall` is NOT in that class: it is
    annotated `-> dict`, so it has no wrap envelope and `_safe`'s flat dict is
    exactly what its advertised OBJECT schema admits. **Its PAYLOAD must be left
    as it is** — the proof this repair is driven by the DECLARED SCHEMA and not by
    "the call failed".

    ⚠️ The two halves are decided by DIFFERENT questions, which is the correction
    #11153 makes: the PAYLOAD follows the declared schema (this test, unchanged),
    and the VERDICT follows whether the dispatch failed (so `tortoise_recall`'s
    refusal now ships `is_error=True` while keeping its dict). Before #11153 this
    test asserted `is_error is False` for the recall arm, which is what let a
    refused call reach the client as a success.

    Both repaired tools returning a client-ACCEPTABLE error is the point: the
    pre-fix payload was refused by the client as a schema violation, so the
    caller could not read the failure at all.
    """
    class _RaisingSDK:
        def _tortoise_fts_query(self, *a, **kw):
            raise RuntimeError("boom-search")

        # #11609: `expand_relationships` retired into `explore_connections`;
        # the door calls that, so the stub must raise from the name it reaches.
        def explore_connections(self, *a, **kw):
            raise RuntimeError("boom-expand")

        def _recall_state(self, *a, **kw):
            raise RuntimeError("boom-recall")

    calls = {"tortoise_search": {"query": "q"},
             "tortoise_expand_relationships": {"point_id": "p1"},
             "tortoise_recall": {"query": "q"}}
    with mock.patch.object(ms, "_get_org_sdk", _RaisingSDK):
        for name, args in calls.items():
            schema = await _registered_schema(name)
            result = await ms.mcp.call_tool(name, args)
            if schema.get("x-fastmcp-wrap-result"):
                assert result.is_error is True, name
                assert result.structured_content is None, name
                assert "boom" in _wire_payload(result)["text"], name
                assert _schema_validates_against(
                    _wire_payload(result), schema), name
            else:
                # Recall: no envelope, so `_safe`'s dict IS the advertised
                # shape — the PAYLOAD is untouched. Its VERDICT is not the
                # payload's business: the dispatch failed, so the client is told
                # so (#11153).
                assert result.structured_content is not None, name
                assert "boom" in json.dumps(result.structured_content), name
                assert result.is_error is True, name
                assert result.structured_content == {
                    "mode": "state", "error": "boom-recall"}, name


@pytest.mark.asyncio
async def test_real_mcp_round_trip_delivers_the_sdk_message(quiet, stdio):
    """The issue's reproduction, end to end through a REAL MCP session.

    The -32602 in the report is raised by the CLIENT validating
    `structuredContent` against the advertised `outputSchema`, so reading
    `mcp.call_tool`'s ToolResult cannot establish it. This test speaks real
    JSON-RPC to the server (in-memory transport) and asserts on what a client
    actually receives: no `structuredContent`, `isError` set, and the SDK's own
    message intact — where before the fix the whole call was replaced by a
    schema complaint about a payload nobody could read.
    """
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    class _RaisingSDK:
        def _tortoise_fts_query(self, *a, **kw):
            raise RuntimeError(
                "Type mismatch: expected Null or VectorF32 but was List")

    with mock.patch.object(ms, "_get_org_sdk", _RaisingSDK):
        async with Client(ms.mcp) as client:
            # ⛔ READ FROM `get_tool`, NOT `list_tools` (#11609 lane P11):
            # `tortoise_search` retired forward into `tortoise_search_knowledge`, so it is
            # no longer ADVERTISED — but its declaration is kept on purpose and the #3883
            # shim still serves it with the array envelope, which is exactly the subject
            # of this test (the client validates `structuredContent` against the tool's OWN
            # advertised `outputSchema`, and that is where the -32602 came from). Reading
            # the schema by NAME keeps the case measuring the #8482 repair instead of
            # disappearing with the door; the live container's own no-schema property is
            # pinned separately in `tests/test_11609_read_containers.py`.
            advertised = await _registered_schema("tortoise_search")
            result = await client.call_tool(
                "tortoise_search", {"query": "positioning", "limit": 10},
                raise_on_error=False)
            with pytest.raises(ToolError) as raised:
                await client.call_tool(
                    "tortoise_search", {"query": "positioning", "limit": 10})

    assert result.is_error is True
    assert result.structured_content is None
    assert "VectorF32" in _wire_payload(result)["text"]
    # The message reaches the caller's error channel instead of being replaced
    # by the schema complaint the issue reported.
    assert "VectorF32" in str(raised.value)
    # ...and the schema is UNCHANGED: this is not a relaxation.
    assert advertised["properties"]["result"]["type"] == "array"


@pytest.mark.asyncio
async def test_the_auth_gate_is_classified_through_a_wrap_envelope(monkeypatch):
    """The stdio auth gate, read through the envelope it gets wrapped in.

    The gate's refusal is a dict, so for a `-> list[dict]` tool FastMCP wraps
    it and a TOP-LEVEL `payload.get("error")` probe misses it — the call was
    recorded as `ok` while it had failed. That is the same "a failure that
    reads as a success" class as #8482, and the reason the defect could go
    unnoticed (#8135). The repair also makes the refusal legible, where it used
    to arrive as a -32602 about the envelope.
    """
    events: list[dict] = []
    monkeypatch.setattr(
        ms, "_emit_mcp_tool_call_telemetry",
        lambda org, name, status, latency, kind, count=None:
        events.append({"status": status, "error_kind": kind}))
    # Deterministic gate: `is_dev_mode()` reads TORTOISE_API_KEY at call time.
    monkeypatch.setattr(ms, "_is_dev_mode", lambda: False)
    token = ms._transport_mode.set("stdio")
    try:
        result = await ms.mcp.call_tool("tortoise_search", {"query": "q"})
    finally:
        ms._transport_mode.reset(token)

    assert events and events[0]["status"] == "auth_error"
    assert events[0]["error_kind"] == "stdio_auth_gate"
    assert result.is_error is True
    assert result.structured_content is None
    assert "Authentication required" in _wire_payload(result)["text"]


@pytest.mark.asyncio
async def test_a_non_gate_auth_refusal_is_not_labelled_the_stdio_gate(monkeypatch):
    """The `auth_error` STATUS is right; the #236 KIND is not the producer.

    The classifier stamps `stdio_auth_gate` only for the stdio gate's own
    refusal. Other producers open with the same `Authentication required` prefix
    — `_safe`'s unset-transport refusal (`tortoise/mcp_server.py`,
    `_transport_mode is None`) is one — so a prefix-only classifier claims them
    for #236 and the metric no longer isolates the gate. The kind must follow the
    TRANSPORT that refused.

    ⛔ The original subject (`tortoise_packs_list` with an HTTP tenant context,
    mid-flight in #11609 batch 1's archive) was the only handler whose OWN text
    carried the prefix. An earlier retarget of this test to
    `tortoise_manage_sources` was VACUOUS and a reviewer proved it: that refusal
    reads `No team context (HTTP mode required)`, so the branch this test is
    about never ran and forcing `error_kind = "stdio_auth_gate"` inside it left
    the test green. `_transport_mode = None` enters the branch for real.
    """
    events: list[dict] = []
    monkeypatch.setattr(
        ms, "_emit_mcp_tool_call_telemetry",
        lambda org, name, status, latency, kind, count=None:
        events.append({"status": status, "error_kind": kind}))
    token = ms._transport_mode.set(None)
    try:
        result = await ms.mcp.call_tool("tortoise_search", {"query": "q"})
    finally:
        ms._transport_mode.reset(token)

    assert events and events[0]["status"] == "auth_error", events
    assert events[0]["error_kind"] is None, (
        "a non-gate `Authentication required` refusal took the #236 stdio "
        f"gate's kind: {events[0]['error_kind']!r}")
    # ...and the refusal is still legible to the client.
    assert result.is_error is True
    assert result.structured_content is None
    assert "Authentication required" in _wire_payload(result)["text"]


# ── The two review findings that pin cost and readability ──────────────────

@pytest.mark.asyncio
async def test_a_union_envelope_is_classified_once_not_every_success(quiet):
    """A union tool's legitimate non-list success must not be re-classified
    (via a full `mcp.get_tool` rebuild) on every dispatch.

    `tortoise_delete_entity` returns a bool and `tortoise_query` returns
    `{results, total, hasMore}` on the paginated path — both non-list, so both
    reach `_maybe_wrap_envelope_violation` on EVERY success and would resolve
    the schema each time. `_wrap_envelope_schema` memoises the classification
    per stored tool, so the rebuild is paid once per tool.

    Non-vacuity is proven in-process: the same 20 dispatches are then measured
    with the memo NEUTRALISED (`_local_tool_cache_key` forced to ``None``), and
    the count must double. Before this memo existed the count was the
    neutralised one for every dispatch.
    """
    def _union() -> list[dict] | dict:
        return {"results": [], "total": 0, "hasMore": False}

    _probe("_8482_union_memo", _union)

    async def _run(*, neutralise: bool) -> int:
        ms._WRAP_ENVELOPE_SCHEMA_CACHE.clear()
        seen: list[str] = []
        real_get_tool = ms.mcp.get_tool

        async def _counting(name, *a, **k):
            seen.append(name)
            return await real_get_tool(name, *a, **k)

        patches = [mock.patch.object(ms.mcp, "get_tool", _counting)]
        if neutralise:
            patches.append(mock.patch.object(
                ms, "_local_tool_cache_key", lambda name: None))
        for p in patches:
            p.start()
        try:
            for _ in range(20):
                result = await ms.mcp.call_tool("_8482_union_memo", {})
                assert result.is_error is False
                assert result.structured_content == {
                    "result": {"results": [], "total": 0, "hasMore": False}}
        finally:
            for p in reversed(patches):
                p.stop()
        return len(seen)

    try:
        cached = await _run(neutralise=False)
        uncached = await _run(neutralise=True)
    finally:
        _drop("_8482_union_memo")

    # The neutralised arm is FastMCP's own dispatch lookup PLUS the seam's read
    # on every call (2 × 20). The memoised arm keeps only the dispatch lookups
    # plus the ONE classification the cache now holds.
    assert uncached == 40, (
        f"neutralised arm measured {uncached} get_tool calls over 20 union "
        "dispatches; expected 20 dispatch + 20 seam")
    assert cached == 21, (
        f"the union success re-resolved the schema per dispatch: {cached} "
        "get_tool calls (21 = 20 FastMCP dispatch lookups + 1 classification)")


@pytest.mark.asyncio
async def test_a_replaced_component_is_not_served_from_the_memo(quiet):
    """A name re-registered in place must not answer from the memo.

    ``FastMCPAdapter.register_all`` skips a duplicate, but FastMCP's own
    ``add_tool`` REPLACES on a duplicate name. The memo is keyed on the stored
    component, so a replacement must miss rather than answer with the replaced
    schema's classification — otherwise the reverse of this PR's bug comes
    back: a union tool's legitimate dict success would be judged against a
    stale ``array`` envelope and repaired into a visible failure.

    Non-vacuity: the memo is cleared and primed with the ARRAY classification
    before the replacement registers; reverting ``_local_tool_cache_key`` to
    the pre-fix ``component.key`` form (dropping the ``id`` half) makes the
    second call answer from that entry and ``is_error`` flip to True. The
    address-recycling half of the same property is pinned deterministically in
    :func:`test_a_removed_and_re_added_component_is_not_served_from_the_memo`.
    """
    def _array() -> list[dict]:
        return [{"id": "p1"}]

    def _union() -> list[dict] | dict:
        return {"results": [], "total": 0, "hasMore": False}

    _probe("_8482_stale", _array)
    try:
        ms._WRAP_ENVELOPE_SCHEMA_CACHE.clear()
        # Prime the memo with the ARRAY classification. A list success is
        # short-circuited by the pre-filter and never reaches the schema read,
        # so prime the classifier directly — it is the unit that memoises.
        assert await ms._wrap_envelope_schema("_8482_stale") is not None
        assert ms._WRAP_ENVELOPE_SCHEMA_CACHE, "priming cached nothing"

        # Same name, different envelope shape.
        _probe("_8482_stale", _union)

        result = await ms.mcp.call_tool("_8482_stale", {})
        assert result.is_error is False, (
            "a replaced component was served from the memo: the union tool's "
            "legitimate dict success was repaired against the stale array "
            "classification")
        assert result.structured_content == {
            "result": {"results": [], "total": 0, "hasMore": False}}
    finally:
        ms._WRAP_ENVELOPE_SCHEMA_CACHE.clear()
        _drop("_8482_stale")


@pytest.mark.asyncio
async def test_a_removed_and_re_added_component_is_not_served_from_the_memo(quiet):
    """A key built from an ``id`` is sound only while something holds the object.

    ``remove_tool`` drops the component, so CPython can reuse its address for
    a later component under the same key — the memo would then answer with the
    replaced schema and repair a legitimate success into a visible failure,
    which is the reverse of this PR's bug. The cache VALUE holds the component
    itself, which pins that identity. The first assertion is the pin and is
    deterministic; the rest drives the path it protects.
    """
    def _array() -> list[dict]:
        return [{"id": "p1"}]

    def _union() -> list[dict] | dict:
        return {"results": [], "total": 0, "hasMore": False}

    _probe("_8482_readd", _array)
    try:
        ms._WRAP_ENVELOPE_SCHEMA_CACHE.clear()
        assert await ms._wrap_envelope_schema("_8482_readd") is not None
        live = ms._local_tool_component("_8482_readd")
        pinned = next(iter(ms._WRAP_ENVELOPE_SCHEMA_CACHE.values()))[0]
        assert pinned is live, (
            "the memo key embeds the component's address but the entry does "
            "not hold the component, so that address can be recycled by a "
            "later component and the key collides")

        _drop("_8482_readd")
        gc.collect()
        _probe("_8482_readd", _union)

        result = await ms.mcp.call_tool("_8482_readd", {})
        assert result.is_error is False, (
            "a removed-and-re-added component was served from the memo: a "
            "union tool's legitimate dict success was repaired")
        assert result.structured_content == {
            "result": {"results": [], "total": 0, "hasMore": False}}
    finally:
        ms._WRAP_ENVELOPE_SCHEMA_CACHE.clear()
        _drop("_8482_readd")


@pytest.mark.asyncio
async def test_a_repaired_error_is_never_message_less(quiet):
    """A `-> list[dict]` tool that returns `None` ships `{"result": None}` —
    a schema violation with NO text block. The repair used to rewrite it to
    `is_error=True` with `content=[]`: an error the caller cannot read, which
    is exactly the unreadable degradation #8482 exists to prevent. When the
    kept content is empty the repair must SYNTHESISE a message naming the tool
    and the violated schema.

    No typed registry tool has this return path today (measured at the #14248
    head: no typed handler RETURNS `None` on its own path — the only `return
    None` among the nine sits inside the nested `_filter_and_annotate_claim_class`
    helper that `tortoise_search`'s handler calls, whose own docstring says
    "`None` means THE CLASS READ FAILED": a sentinel on that helper's degraded
    path, not the handler's result) — the test pins the class, not a live
    producer.
    """
    def _none() -> list[dict]:
        return None  # type: ignore[return-value]

    _probe("_8482_none", _none)
    try:
        result = await ms.mcp.call_tool("_8482_none", {})
        schema = await _registered_schema("_8482_none")
    finally:
        _drop("_8482_none")

    assert result.is_error is True
    assert result.structured_content is None
    assert _schema_validates_against(_wire_payload(result), schema)
    text = _wire_payload(result)["text"]
    assert text.strip(), "a repaired error must never be message-less"
    assert "_8482_none" in text, "the message must name the tool"
    assert "array" in text, (
        "the message must name the schema violation it repaired")
