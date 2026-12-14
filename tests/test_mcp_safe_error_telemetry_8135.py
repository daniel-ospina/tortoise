"""#8135 — a payload-carried `_safe` failure must not be recorded `status="ok"`.

WHY THIS FILE EXISTS
--------------------
`_safe` does not raise: an SDK exception becomes an `_SafeError` (a dict
subclass) that the tool RETURNS. The `mcp_tool_call` classifier in
``_wrapped_call_tool`` is exception-driven, so a swallowed failure reached the
emitter with ``status="ok"``, ``error_kind=None`` — measured on the pre-fix
tree for a quota rejection and for an unrecognised recall mode. The series is
where the #888/#3834 friction evidence and the activation scorecard's stage 4/5
are measured, so a failed retrieval was indistinguishable from a successful one
there.

The tests below pin the four payload classes the issue asked to be sampled, and
— more importantly — the two FALSE POSITIVES a cheaper fix would have created:

* a SUCCESSFUL write whose result carries a user prop literally named ``error``
  (#3926's discriminator) must stay ``ok``;
* a dispatch that RECOVERED from a secondary `_safe` failure
  (``tortoise_suggest_entry_points``' exact shape) must stay ``ok``.

The discriminator cannot be the `_SafeError` type at the seam — FastMCP
serializes the payload through ``pydantic_core.to_jsonable_python``, so the
dict that arrives is a plain dict (``test_the_type_is_gone_at_the_seam`` pins
that measurement, because it is the premise the whole fix rests on).
"""
from __future__ import annotations

import contextlib

import pytest
from fastmcp.tools import FunctionTool

from tortoise import mcp_server as ms

# ── Harness ───────────────────────────────────────────────────────────────

@pytest.fixture
def events(monkeypatch):
    """Capture emitted rows, and make sure no analytics write leaves the box."""
    captured: list[dict] = []

    def _capture(org_id, tool_name, status, latency_ms, error_kind,
                 result_count=None):
        captured.append({"tool_name": tool_name, "status": status,
                         "error_kind": error_kind,
                         "result_count": result_count})

    monkeypatch.setattr(ms, "_emit_mcp_tool_call_telemetry", _capture)
    return captured


@pytest.fixture
def stdio(monkeypatch):
    """A transport mode, so `_safe`'s fail-closed gate does not pre-empt the
    SDK call these tests are about."""
    token = ms._transport_mode.set("http")
    yield
    ms._transport_mode.reset(token)


def _probe(name: str, fn) -> None:
    ms.mcp.add_tool(FunctionTool.from_function(fn, name=name, description=name))


def _drop(name: str) -> None:
    with contextlib.suppress(Exception):
        ms.mcp.local_provider.remove_tool(name)


async def _call(name: str, fn, arguments: dict | None = None):
    """Register a probe tool, call it through the REAL dispatch seam, drop it."""
    _probe(name, fn)
    try:
        return await ms.mcp.call_tool(name, arguments or {})
    finally:
        _drop(name)


class _QuotaSDK:
    def _query(self, *a, **kw):
        raise _quota_error()


class _BundleSDK:
    def _create_point(self, *a, **kw):
        raise _bundle_error()


class _GenericSDK:
    def _query(self, *a, **kw):
        raise RuntimeError("connection reset by peer")


def _quota_error():
    from tortoise.quota import QuotaExceededError
    return QuotaExceededError("points quota exceeded")


def _bundle_error():
    from tortoise.exceptions import BundleValidationError
    return BundleValidationError(
        [{"section": "points", "index": 0, "message": "missing endpoint"}])


# ── The four sampled payload classes (issue Indicator 1) ──────────────────

@pytest.mark.asyncio
async def test_quota_rejection_is_recorded_as_a_failure(events, stdio):
    """``ERR_QUOTA`` — an object-annotated tool, whose dict the schema ACCEPTS.

    This is the case #8482's envelope repair cannot reach: the payload is
    schema-legal, so nothing downstream marks it, and pre-fix it read ``ok``.
    """
    def quota_tool() -> dict:
        return ms._safe(_QuotaSDK()._query, "statement")

    result = await _call("_8135_quota", quota_tool)

    assert result.structured_content == {"error": "points quota exceeded",
                                        "code": ms.ERR_QUOTA}
    row = events[-1]
    assert row["status"] == "exec_error", row
    assert row["error_kind"] == "safe_error", row
    # #3675: a failure returned no collection, so the count is UNKNOWN — never
    # 0, which would claim the call returned an empty result set.
    assert row["result_count"] is None, row


@pytest.mark.asyncio
async def test_bundle_validation_failure_is_recorded_as_a_failure(events, stdio):
    """``ERR_BUNDLE_INVALID`` — the code and its ``violations`` ride through."""
    def bundle_tool() -> dict:
        return ms._safe(_BundleSDK()._create_point, "statement", "x")

    result = await _call("_8135_bundle", bundle_tool)

    assert result.structured_content["code"] == ms.ERR_BUNDLE_INVALID
    row = events[-1]
    assert row["status"] == "exec_error", row
    assert row["error_kind"] == "safe_error", row


@pytest.mark.asyncio
async def test_a_code_less_safe_error_is_recorded_as_a_failure(events, stdio):
    """A tool body that answers with an `_SafeError` of its OWN, with no ``code``.

    The generic branch of `_safe` and tool-built failures carry only ``error``,
    so a code-based discriminator would miss them entirely — which is why the
    recording hangs off the TYPE (`_SafeError.__init__`) rather than off a list
    of construction sites.
    """
    def bad_mode() -> dict:
        return ms._SafeError({"mode": "bogus",
                              "error": "recall mode 'bogus' not recognized"})

    await _call("_8135_badmode", bad_mode)

    row = events[-1]
    assert row["status"] == "exec_error", row
    assert row["error_kind"] == "safe_error", row


@pytest.mark.asyncio
async def test_the_real_recall_tool_is_classified_through_its_wider_payload(
        events, stdio, monkeypatch):
    """The FLAGSHIP retrieval tool, driven through its real body (#8135 P1).

    `tortoise_recall` does NOT return the `_SafeError` verbatim: it answers
    ``{"mode": mode, **results}`` — a NEW plain dict. Whole-dict equality
    therefore never matched it, and a swallowed quota/backend failure on
    ``tortoise_recall`` (one of only three names in
    `RETRIEVAL_TOOL_ALLOWLIST`, i.e. the population stage 4/5 measures) was
    still recorded ``ok``. The match must use the identifying ``error`` text
    `_safe` produced in this dispatch, which survives the spread.

    Pre-fix this asserts ``ok``: that is what makes it a pin and not a
    restatement of the #8482 envelope repair (which cannot reach a ``-> dict``
    tool at all — there is no wrap envelope to repair).
    """
    class _RaisingRecallSDK:
        def _recall_state(self, *a, **kw):
            raise _quota_error()

    monkeypatch.setattr(ms, "_get_org_sdk", _RaisingRecallSDK)

    result = await ms.mcp.call_tool("tortoise_recall", {"query": "q"})

    # The wire is unchanged: the caller still sees the mode-spread failure.
    assert result.structured_content == {
        "mode": "state", "error": "points quota exceeded",
        "code": ms.ERR_QUOTA}
    row = events[-1]
    assert row["status"] == "exec_error", (
        "tortoise_recall reshapes the _SafeError into {mode, **results}; a "
        f"whole-dict match misses it and the failure reads ok: {row}")
    assert row["error_kind"] == "safe_error", row
    # A failure returned no collection — unknown, never 0 (#3675).
    assert row["result_count"] is None, row


@pytest.mark.asyncio
async def test_a_plain_dict_payload_is_still_recorded_ok_at_the_seam(
        events, stdio):
    """WHY #9084 had to move the producers, not the seam.

    Since #9084 the tool surface answers a refusal with an `_SafeError`
    (`tests/test_mcp_refusal_telemetry_9084.py` pins that, per tool). This test
    pins the seam's OTHER half, which did not change: a payload that is NOT an
    `_SafeError` still reads ``ok`` even when it carries an ``error`` key.

    That is deliberate, not a residual. The seam cannot key on ``"error" in
    payload`` — a *successful* write returns the created node's own props and a
    user prop may be literally named ``error`` (#3926, pinned in the next test).
    There is no way to tell those two payloads apart AT THE SEAM, so the fix
    belongs where the tool author chooses the payload shape. If a producer is
    ever added that answers a refusal with a plain dict, THIS is the test that
    explains why it reads ``ok`` — and
    ``tests/test_mcp_refusal_telemetry_9084.py::test_no_served_tool_body_returns_a_plain_dict_refusal``
    is the gate that refuses one.

    THE GATE'S SCOPE, STATED AS THE SHAPE IT MATCHES (never as an impossibility).
    It walks the SERVED surface, live AND retired, and follows `return
    helper(...)` and a returned name, but what it CLASSIFIES is one shape: a
    dict LITERAL carrying a CONSTANT ``"error"`` key. It is therefore not a
    proof that a refusal the gate cannot see cannot be written. The named
    limits live in ``tests/test_mcp_refusal_telemetry_9084.py`` under
    "WHAT THE GATE STILL DOES NOT SEE"; one of them is live today — a **PARTIAL**
    summary of ``tortoise_overview()`` with no ``section`` still nests each
    section's payload one level down (``combined[sec] = result``), which the seam's
    two-level read does not reach, so such a section is recorded ``ok``. A
    **TOTAL** outage is NOT that shape: since #11153 it returns the refusal at the
    TOP level, so the wire says `isError: true` and the row stops reading ``ok``.
    Stating the qualifier is what keeps this paragraph from teaching a lane to
    "restore" the nesting for the total case. A KEYLESS refusal
    is the other boundary: the seam classifies one only when the body returns
    an `_SafeError` (the exact-payload arm), and the gate cannot match a
    keyless dict at all — the last served body that answered one with a plain
    dict (``tortoise_pack_install``'s rejected manifest) is converted, and its
    behaviour is pinned in the 9084 module. A refusal written in an
    unclassified shape widens the gate; a green run on the gate is coverage of
    the shape above and of nothing else.
    """
    def plain_dict_tool() -> dict:
        return {"mode": "bogus",
                "error": "recall mode 'bogus' not recognized — use state|gaps"}

    await _call("_8135_plain", plain_dict_tool)

    row = events[-1]
    assert row["status"] == "ok", (
        "the type, not key presence, is the discriminator (#3926) — a payload "
        f"that is not an _SafeError must stay ok: {row}")


@pytest.mark.asyncio
async def test_generic_sdk_exception_is_recorded_as_a_failure(events, stdio):
    """A bare SDK exception: pre-fix, the whole exception class vanished."""
    def generic_tool() -> dict:
        return ms._safe(_GenericSDK()._query, "statement")

    await _call("_8135_generic", generic_tool)

    row = events[-1]
    assert row["status"] == "exec_error", row
    assert row["error_kind"] == "safe_error", row


@pytest.mark.asyncio
async def test_a_union_envelope_tool_is_classified_through_the_envelope(
        events, stdio):
    """A ``-> list[dict] | dict`` tool ships ``{"result": <failure>}`` UNREPAIRED.

    This is the read-through's only non-vacuous producer — the shape the ARCHIVED
    ``tortoise_query`` carried (``archive/mcp-tools/b12-last-three/``). FastMCP wraps the result
    (``{"result": ...}``, wrap marker set), but the envelope admits a dict
    (``anyOf`` in the generated ``result`` schema), so ``_violates_wrap_envelope``
    answers ``False`` and #8482's repair deliberately does NOT fire
    (``mcp_server.py::_violates_wrap_envelope``: ``anyOf``/undeclared → False).
    A TOP-LEVEL-ONLY read in ``_returned_safe_failure`` therefore leaves this row
    ``ok`` — which is the fail-open hole #8135 closes.

    Deliberately NOT the ``-> list[dict]`` case: pre-#8135 that row already read
    ``exec_error``/``safe_error`` via the #8482 envelope repair, so it cannot
    prove the read-through fires (see the agreement check below).
    """
    def union_tool(query: str = "q") -> list[dict] | dict:
        return ms._safe(_QuotaSDK()._query, query)

    result = await _call("_8135_union", union_tool, {"query": "q"})

    assert result.structured_content == {
        "result": {"error": "points quota exceeded", "code": ms.ERR_QUOTA}}
    assert result.is_error is True, (
        "#8482 leaves the union envelope's PAYLOAD alone (a dict result is admitted), "
        "but #11153 makes the VERDICT truthful: the dispatch failed, so the client "
        "is told so. Before #11153 this asserted `is False`.")
    row = events[-1]
    assert row["status"] == "exec_error", row
    assert row["error_kind"] == "safe_error", row


def test_returned_safe_failure_matches_a_failure_spread_into_a_wider_payload():
    """`tortoise_recall`'s shape: ``{"mode": ..., **_safe_failure}``.

    The failure is a NEW dict, so whole-dict equality cannot match it. The
    identifying ``error`` text can — and only that text: a payload carrying a
    DIFFERENT message, a non-string ``error`` (the wait-bound refusal's
    ``{"error": {code, message}}``), or a success whose user prop happens to be
    named ``error`` must all stay unmatched (the false-positive direction).
    """
    failure = ms._SafeError({"error": "points quota exceeded",
                            "code": ms.ERR_QUOTA})
    token = ms._dispatch_safe_failures.set([failure])
    try:
        spread = {"mode": "state", **failure}
        assert spread != failure, "premise: the spread is a different dict"
        assert ms._returned_safe_failure(spread) is failure
        # ...and still through a wrap envelope, for a union-annotated tool.
        assert ms._returned_safe_failure(
            {"result": {"mode": "state", **failure}}) is failure
        # A DIFFERENT message this dispatch never produced is not a match.
        assert ms._returned_safe_failure(
            {"mode": "state", "error": "a user prop"}) is None
        # A non-string `error` (the wait-bound refusal shape) is not a `_safe`
        # failure and must not be matched by it.
        assert ms._returned_safe_failure(
            {"error": {"code": ms.ERR_TIMEOUT, "message": "x"}}) is None
        # An unrelated payload with no text at all is not a match.
        assert ms._returned_safe_failure({"mode": "state"}) is None
    finally:
        ms._dispatch_safe_failures.reset(token)


def test_returned_safe_failure_reads_through_the_envelope():
    """The read-through itself: delete the inner candidate and this fails.

    ``_returned_safe_failure`` keeps TWO candidates (the payload, and the
    ``result`` inside a FastMCP wrap envelope) because ``_safe_failure_message``
    established that shape for #8482. This pins the inner one directly, so the
    read-through cannot be removed silently while the union-envelope test above
    happens to pass for another reason.
    """
    failure = {"error": "points quota exceeded", "code": ms.ERR_QUOTA}
    token = ms._dispatch_safe_failures.set([failure])
    try:
        assert ms._returned_safe_failure({"result": dict(failure)}) == failure
        # The top-level candidate still works — an object-annotated tool.
        assert ms._returned_safe_failure(dict(failure)) == failure
        # ...and a payload that is neither shape is not a recorded failure.
        assert ms._returned_safe_failure({"result": {"other": 1}}) is None
        assert ms._returned_safe_failure({"result": [failure]}) is None
    finally:
        ms._dispatch_safe_failures.reset(token)


@pytest.mark.asyncio
async def test_an_array_envelope_tool_agrees_with_the_repair(events, stdio):
    """A ``-> list[dict]`` tool: #8482's repair ALREADY produces this pair.

    An AGREEMENT check between the two producers of ``exec_error``/``safe_error``
    (the payload classification and the envelope repair) — not a pin on the
    read-through: pre-#8135 this row read the same pair via the repair, so it
    cannot tell the two apart. Kept so a divergence (one producer moving, the
    other not) is visible.
    """
    def search_tool(query: str = "q") -> list[dict]:
        return ms._safe(_QuotaSDK()._query, query)

    await _call("_8135_search", search_tool, {"query": "q"})

    row = events[-1]
    assert row["status"] == "exec_error", row
    assert row["error_kind"] == "safe_error", row


# ── The false positives a cheaper fix would create ────────────────────────

@pytest.mark.asyncio
async def test_a_success_carrying_a_user_prop_named_error_stays_ok(events, stdio):
    """#3926's discriminator, at the TELEMETRY seam.

    A successful SDK write returns the node's own property dict, which may have
    a user-supplied key literally named ``error``. A fix gated on ``"error" in
    payload`` would reclassify every such write as a failure — which is exactly
    why `_SafeError` is a dict SUBCLASS in the first place.
    """
    def write_tool() -> dict:
        return {"id": "pt_1", "error": "a user prop", "pointKind": "statement"}

    result = await _call("_8135_user_prop", write_tool)

    assert result.structured_content["id"] == "pt_1"
    row = events[-1]
    assert row["status"] == "ok", row
    assert row["error_kind"] is None, row


@pytest.mark.asyncio
async def test_a_dispatch_that_recovered_from_a_secondary_failure_stays_ok(
        events, stdio):
    """``tortoise_suggest_entry_points``' exact shape.

    It calls `_safe(fts_query)` and, when that fails, returns a DIFFERENT
    `_safe` call's result. The dispatch SUCCEEDED. A "did any `_safe` call
    fail?" flag would record it as ``exec_error`` — the failure column would
    fill with successful calls, which is the same class of defect in reverse.
    """
    class _RecoveredSDK:
        def _tortoise_fts_query(self, *a, **kw):
            raise RuntimeError("fts backend down")

        def suggest_entry_points(self, *a, **kw):
            return [{"id": "pt_1", "name": "Acme"}]

    def recovering_tool(query: str = "q") -> list[dict]:
        try:
            results = ms._safe(_RecoveredSDK()._tortoise_fts_query, query)
            if isinstance(results, list) and results:
                return results
        except Exception:  # pragma: no cover - mirrors the real tool
            pass
        return ms._safe(_RecoveredSDK().suggest_entry_points, query)

    result = await _call("_8135_recovered", recovering_tool, {"query": "q"})

    assert result.structured_content == {"result": [{"id": "pt_1",
                                                     "name": "Acme"}]}
    row = events[-1]
    assert row["status"] == "ok", (
        "a dispatch that recovered from a secondary `_safe` failure succeeded; "
        f"recording it as a failure is a false positive: {row}")


# ── The premise the fix rests on, and the channel it must not touch ───────

@pytest.mark.asyncio
async def test_the_type_is_gone_at_the_seam(events, stdio):
    """MEASUREMENT: FastMCP rebuilds the payload, so the type cannot be used.

    This is why the discriminator is recorded in `_safe` and matched by value
    rather than read here. If a future fastmcp release preserves the subclass,
    this test fails and the fix can be simplified — the failure would be
    informative, not a regression.
    """
    def quota_tool() -> dict:
        return ms._safe(_QuotaSDK()._query, "statement")

    result = await _call("_8135_type", quota_tool)

    assert isinstance(result.structured_content, dict)
    assert not isinstance(result.structured_content, ms._SafeError), (
        "the `_SafeError` type survived serialization — `_returned_safe_failure` "
        "can be simplified to an isinstance check")


@pytest.mark.asyncio
async def test_the_payload_is_unchanged_by_the_classification(events, stdio):
    """#8135 is a TELEMETRY fix: the PAYLOAD the client receives is unchanged.

    ⛔ Named `payload`, not `wire` (review round 8): the WIRE verdict did change
    with #11153, so a name promising "the wire is unchanged" sat directly above an
    assertion that it changed. A lane grepping that phrase would land here and
    either revert the #11153 assertion or read the #8135 contract as unguarded.
    Same ``structured_content``, same text — that is what is pinned; ``is_error``
    and the analytics row are asserted separately, one line each, so the two
    concerns stay legible: ``is_error`` is now ``True`` (#11153; before that
    change this asserted ``False``) and the analytics row says ``exec_error``.
    """
    def quota_tool() -> dict:
        return ms._safe(_QuotaSDK()._query, "statement")

    result = await _call("_8135_wire", quota_tool)

    assert result.structured_content == {"error": "points quota exceeded",
                                        "code": ms.ERR_QUOTA}
    assert result.is_error is True, "#11153: the refusal's verdict must be an error"
    assert "points quota exceeded" in "".join(
        getattr(b, "text", "") for b in (result.content or ()))
    assert events[-1]["status"] == "exec_error"


def test_safe_outside_a_dispatch_is_unchanged():
    """`_safe` driven directly (no MCP seam) must not need a dispatch holder.

    The holder is only open inside `_wrapped_call_tool`; `_note_safe_failure`
    is a no-op otherwise, and the return value is the same `_SafeError`.
    """
    token = ms._transport_mode.set("http")
    try:
        assert ms._dispatch_safe_failures.get() is None, (
            "a holder leaked out of a previous dispatch")
        result = ms._safe(_QuotaSDK()._query, "statement")
    finally:
        ms._transport_mode.reset(token)

    assert isinstance(result, ms._SafeError)
    assert result == {"error": "points quota exceeded", "code": ms.ERR_QUOTA}


# ── the SCRUBBER must redact hosts, not prose ────────────────────────────────
#
# `_scrub_error` is the last thing a caller sees of a refusal (`_safe` runs every
# error through it). Its bare-host rule was `(host=|at |to )[\w.-]+`, which has no
# word boundary, so it rewrote ordinary ENGLISH: a refusal's own instruction came
# back as ``configured at ***`` (``at all``) and ``treat *** call`` (the tail of
# ``treat this``). Two repo tests exist only to keep message wording out of those
# forms — the workaround signature — while every message that did not know about
# it was mangled silently. Measured live 2026-11-29 on the hosted graph's own
# refusal text.


def test_the_scrubber_leaves_ordinary_english_alone():
    for sentence in (
        "the write was not applied at all, so re-issue it",
        "The caller must not treat this call as successful",
        "what next",
        "it was written to the record",
        "the record was configured at build time",
        "it failed at scale",
        "the point was stored to the graph",
        # ⛔ SENTENCE-FINAL, which is where the token class used to fail
        # (#14846 R6): `[\w.-]+` swallowed the full stop, so the token became
        # `all.` — not on the stoplist — and the sentence came back `at ***`
        # with its own terminator DELETED. The word is on the list; the
        # tokeniser was wrong. These rows are the boundary that pins it.
        "the write was not applied at all.",
        "it failed at scale.",
        "Not applied at all.",
        # ⛔ THE COMMON FUNCTION WORDS (#14846 R7). The stoplist is the only
        # boundary, so its MEMBERSHIP is the control: a missing `be`/`for`/`with`
        # mangles every message that uses it, in the sentence a caller acts on
        # (measured: "could not be shown to be free" → "…to *** free", and
        # "omit valid_to for an undated tombstone" → "…valid_to *** an…").
        "the write could not be shown to be free",
        "omit valid_to for an undated tombstone",
        "compare it with the record before you retry",
        "it was refused and so the write did not land",
    ):
        assert ms._scrub_error(sentence) == sentence, (
            f"the scrubber rewrote prose: {ms._scrub_error(sentence)!r}")


def test_the_scrub_helpers_are_bound_before_the_main_guard():
    """⛔ DEFINITION ORDER IS THE CONTROL, not a style preference (#14846 R2 P1).

    ``main()`` blocks in ``mcp.run(transport="stdio")``, so on
    ``python -m tortoise.mcp_server`` (and ``python tortoise/mcp_server.py``) the
    ``__main__`` guard runs BEFORE any statement below it: a helper defined under
    the guard is never bound while the server serves, and the FIRST error through
    ``_scrub_error`` — the last transform on every MCP error, via ``_safe`` —
    raised ``NameError: name '_scrub_error_hosts' is not defined``, replacing that
    door's entire error surface (this PR's own ``WriteNotLandedError`` refusal
    included). Measured: a first cut of this fix put the block under the guard and
    the suite stayed green, because the only subprocess test on that door asserts
    ``tools/list`` and successful calls and never takes an error path.

    So this row grades the ORDER itself, which is the mutant it must catch: move
    the definitions back under the guard and it reddens, with no dependency on a
    DB, a subprocess, or a tool call.
    """
    from pathlib import Path

    src = Path(ms.__file__).read_text(encoding="utf-8")
    guard = src.index('if __name__ == "__main__":')
    for defined in ("_SCRUB_AFTER_PREP =", "_SCRUB_PROSE =",
                    "def _scrub_error_hosts("):
        assert defined in src, f"{defined!r} is gone"
        assert src.index(defined) < guard, (
            f"{defined.rstrip(' =(')!r} is defined BELOW the __main__ guard — under "
            "`python -m tortoise.mcp_server` it is never bound, and every scrubbed "
            "error raises NameError instead")


def test_the_stoplist_exempts_prose_and_still_redacts_a_label():
    """BOTH directions of the stoplist boundary are pinned (#14846 R2 P3).

    Every member is a fail-OPEN exemption, so the set's boundary IS the control's
    boundary. A reviewer found the comment claiming "no write/read" while the set
    held both; the honest statement of the rule is "prose and message vocabulary,
    never a service label", and an unpinned boundary rots into "the list is
    function words only, so `db` belongs here" — which re-opens the leak
    `docs/scoping/2026-10-11-5326-connection-url-redaction.md` rejected.
    """
    # ON the list: a moment in our messages, not a host.
    assert ms._scrub_error("it failed at write time") == "it failed at write time"
    assert ms._scrub_error("retry at startup") == "retry at startup"
    # NOT on it: service labels stay redacted even though they are ordinary words.
    for label in ("db", "cache", "redis", "falkordb", "disk", "run", "pack", "queue"):
        assert ms._scrub_error(f"connect at {label} refused") == (
            "connect at *** refused"), label


def test_the_refusals_own_words_survive_the_scrubber():
    """⛔ THIS PR'S OWN REFUSAL TEXT MUST PASS THROUGH THIS PR'S OWN SCRUBBER.

    #14163 was reported THROUGH the MCP surface, and `_safe` scrubs every error
    there: the message that names the store is rendered by ``_scrub_error``. A
    fresh-context review found the first wording of it mangled by the fixed rule
    itself — ``that arm`` → ``that ***`` (the `at ` fused inside ``that``) and
    ``the journal to have failed`` → ``the journal to *** failed``, which reads as
    a JOURNAL failure in the sentence whose whole purpose is to say the journal did
    NOT fail. Both are the workaround signature this file's header names, so the
    text is now written to survive the rule and this row pins it: every arm of
    ``not_landed_arm_detail`` must come back BYTE-IDENTICAL.

    Do NOT widen ``_SCRUB_PROSE`` to make a sentence pass here — reword it. A
    stoplist entry exempts a real host whose name happens to be that word.
    """
    from tortoise.live_write import not_landed_arm_detail

    class _Refused:
        appended = False
        refusal = "write_failed"
        record = object()   # the seam DECLINED the row (a decision exists)

    class _Outage:
        appended = False
        refusal = "projection_raised"   # the seam RAISED and never answered
        record = None

    class _RecordWithCause:
        cause = "SyntaxError/42601"

    class _RefusedWithCause:
        appended = False
        refusal = "write_failed"
        record = _RecordWithCause()

    class _Appended:
        appended = True

    class _Unarmed:
        appended = False
        refusal = None
        record = None
        armed = False   # READ, not inferred: no record answered for this row

    arms = {
        "journal (the chokepoint raised)": [],
        "record (refused)": [_Refused()],
        "record (refused, cause)": [_RefusedWithCause()],
        "record OUTAGE (the seam raised, never answered)": [_Outage()],
        "unarmed (no record answered)": [_Unarmed()],
        "internal disagreement": [_Appended()],
    }
    for name, sink in arms.items():
        detail = not_landed_arm_detail(sink)
        assert ms._scrub_error(detail) == detail, (
            f"the {name} arm's refusal is mangled by the MCP scrubber — reword "
            f"it, do not widen the stoplist: {ms._scrub_error(detail)!r}")
    # ⛔ AN OUTAGE MUST NOT READ AS A REFUSAL (#14163 R8). Both producers set
    # `appended=False`; only the declined one is a DECISION, and the other leaves
    # `armed` unmeasured. Sending an operator to refusals/policy for an outage
    # costs them the arm's documented remedy (a re-emit after
    # `record_allocator_cli status`), so the two texts must differ and each must
    # say its own nature.
    outage = not_landed_arm_detail([_Outage()])
    refused = not_landed_arm_detail([_Refused()])
    assert outage != refused
    assert "never answered" in outage and "refused" not in outage, outage
    assert "refused" in refused and "never answered" not in refused, refused
    # ⛔ AND "NO DECISION" IS A THIRD THING (#14846 review round 11). The arm is
    # keyed on the MEASURED `armed` flag, never on `record is None` (the class
    # forbids that inference in as many words), and it may not call a write in
    # NEITHER store "healthy" — round 10's text did both.
    unarmed = not_landed_arm_detail([_Unarmed()])
    assert unarmed not in (outage, refused)
    assert "took no decision" in unarmed and "refused" not in unarmed, unarmed
    assert "armed=False" in unarmed, unarmed
    assert "healthy" not in unarmed, unarmed
    assert "NEITHER store" in unarmed, unarmed


def test_the_scrubber_still_redacts_a_SINGLE_LABEL_host():
    """⛔ The narrowing must not cost the case a pure shape rule loses (#14846 R1).

    A single-label service name has the SHAPE of an English word, so a rule that
    demands a dot or a port stops redacting the fleet's own container/k8s names —
    the leak `docs/scoping/2026-10-11-5326-connection-url-redaction.md` rejected
    for the sibling scrubber ("deliberately no dotted-host gate"). These are the
    exact values the first cut of this fix let through (measured on it): every one
    of them came back unchanged where `main` redacted it.
    """
    assert ms._scrub_error("cannot reach the database at falkordb") == (
        "cannot reach the database at ***")
    assert ms._scrub_error("write it to cache before retrying") == (
        "write it to *** before retrying")
    assert ms._scrub_error("the append failed to graphdb") == (
        "the append failed to ***")
    assert ms._scrub_error("a refused write to db") == "a refused write to ***"
    assert ms._scrub_error("write it to redis-primary first") == (
        "write it to *** first")
    # ⛔ AND WHEN THE PREPOSITION IS FUSED TO THE PRECEDING WORD (#14846 R3).
    # There is no `\b` in the rule, deliberately: a boundary is how `treat this`
    # stops matching, but it ALSO stops `into`/`onto`/`that` from matching, and
    # `main` redacted these. Measured at the reviewed head: all three came back
    # unchanged there, i.e. it leaked a host `main` masked.
    assert ms._scrub_error("the write went into falkordb") == (
        "the write went into ***")
    assert ms._scrub_error("written onto cache") == "written onto ***"
    assert ms._scrub_error("that db refused") == "that *** refused"


def test_the_scrubber_still_redacts_a_bare_host_and_port():
    assert ms._scrub_error("connect at api.premiselabs.co failed") == (
        "connect at *** failed")
    assert ms._scrub_error("connect at 10.0.1.5:6379 failed") == (
        "connect at *** failed")
    # A dotless host is still a host when it carries an EXPLICIT port.
    assert ms._scrub_error("connect to localhost:6379 failed") == (
        "connect to *** failed")


def test_the_scrubber_still_redacts_an_explicit_host_and_a_uri_password():
    # `host=` names a host whatever it looks like — no shape requirement applies.
    assert ms._scrub_error("host=db refused") == "host=*** refused"
    assert ms._scrub_error("host=db.internal refused") == "host=*** refused"
    # ⛔ AND A BRACKETED LITERAL RIDES WHOLE (#14846 review round 11). The plain
    # `host=` token class stops at `]`, so the first shipped rule returned
    # `host=***]:6379` — address gone, bracket and port left dangling. A `[`
    # group is its own alternative where `host=` is explicit; `host=` also
    # redacts any OTHER token outside `[\w.-]` (`bolt/db`), which the first rule
    # did and nothing pinned.
    assert ms._scrub_error("host=[::1]:6379 refused") == "host=*** refused"
    assert ms._scrub_error("host=bolt/db refused") == "host=*** refused"
    assert ms._scrub_error("redis://user:pw@host:6379/0") == (
        "redis://***@host:6379/0")


def test_the_scrubber_redacts_a_bracketed_ipv6_and_keeps_a_bracket_of_prose():
    """⛔ BOTH DIRECTIONS OF THE BRACKETED ALTERNATIVE (#14846 review round 11).

    The first cut was `\\[[0-9a-fA-F:]+\\]`, which under- AND over-redacted: an
    IPv4-mapped address (`[::ffff:192.0.2.1]` — dots inside the brackets) and a
    zone id (`[fe80::1%eth0]`) both came back UNCHANGED, which is the fail-OPEN
    direction the 5326 decision exists to close, while `at [a]` / `at [0]` were
    redacted as if prose were a host. A bracketed token is host-shaped only when
    it is an IPv6 literal, and a literal always carries a colon — that colon is
    the whole control, so it is pinned in both directions here rather than
    described.
    """
    for host in ("[::1]:6379", "[::ffff:192.0.2.1]:6379", "[fe80::1%eth0]:6379",
                 "[2001:db8::1]"):
        assert ms._scrub_error(f"connect at {host} refused") == (
            "connect at *** refused"), host
    # The other direction: brackets around prose are prose.
    for prose in ("at [a] rate", "at [0]", "at [x] times"):
        assert ms._scrub_error(prose) == prose, (
            f"a bracketed non-literal was redacted as a host: "
            f"{ms._scrub_error(prose)!r}")


def test_the_bracketed_alternative_does_not_backtrack_quadratically():
    """⛔ THE COLON TEST MUST BE A LOOKAHEAD (#14846 review round 12, measured).

    Written as `[0-9A-Fa-f:.]*` `:` `[0-9A-Fa-f:.]*`, the same class sits on both
    sides of a required literal, so every colon in a run is a split point and
    each split rescans the tail. Measured on the shipped `_scrub_error` with
    `"at [" + ":"*n` and no closing bracket: n=2000 took 108 ms, n=8000 took
    1,977 ms, n=16000 took 6,074 ms (4x per doubling), against 0.035 ms for
    `main`'s rule. `_scrub_error` is the LAST transform on every MCP error
    (`_safe`) and some message text interpolates caller-supplied strings, so a
    crafted colon run stalled the error path for seconds.

    The bound below is deliberately loose — this is a shape probe, not a
    benchmark: the linear form answers this input in ~1 ms, so a 1 s ceiling is
    ~1000x headroom on a loaded box and still catches a quadratic reintroduction
    by three orders of magnitude.
    """
    import time

    payload = "at [" + ":" * 16000
    started = time.perf_counter()
    ms._scrub_error(payload)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, (
        "the bracketed alternative backtracks quadratically: 16k colons took "
        f"{elapsed:.2f}s (linear is ~0.001s). Use a lookahead for the colon "
        "test instead of a second quantified class.")
