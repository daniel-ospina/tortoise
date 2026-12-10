"""#15707 axis 3 — the recording audit trail, and the laundering boundary.

Four behaviours, at the coarsest grain that still fails when the behaviour is
wrong (owner ruling 2026-12-03: coverage is counted in behaviours, never in
assertions):

1. **Anti-laundering.** A write that carries an external ``source`` records that
   URL as the epistemic `:Source` and the recording identity as ``recorded_by``
   — the recorder never REPLACES the source, and no ``agentSession`` `:Source`
   is synthesized. This is the parent issue's ``0% misattribution`` target.
2. **Server ownership.** A caller-supplied ``recorded_by``/``recordedBy`` prop
   is stripped, never stored, never accepted as the audit value (`#2600`'s
   strip-and-ignore posture, extended by the owner ruling).
3. **Additivity.** A write with no recording identity resolves nothing and
   changes no byte: the journal envelope carries no ``recorded_by`` key at all.
   That is what makes this feature safe to land beside every existing journal
   test, and it is a behaviour, not an implementation detail.
4. **Capture + sanitization.** ``from_headers``/``from_env`` capture what a
   harness declares and nothing it does not; control characters are stripped
   and every field is bounded, so an audit value can never forge a second
   journal line.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from tortoise import recording_context as rc
from tortoise.sdk import TortoiseSDK

TEST_GRAPH = "test_15707_provenance_ax_ux"


@pytest.fixture
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(str(tmp_path / "prov.db"), namespace=TEST_GRAPH,
                    event_log_path=str(events / "events.jsonl"))
    yield s
    with contextlib.suppress(Exception):
        s._get_proj().g.query("MATCH (n) DETACH DELETE n")
    s.close()


def _journal_lines(sdk) -> list[dict]:
    path = Path(sdk._event_log_path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _recording(harness="pi", model="deepseek-v4-flash",
               transport="mcp-http") -> rc.RecordingContext:
    return rc.RecordingContext(transport=transport, harness=harness, model=model)


# ── 1. anti-laundering ─────────────────────────────────────────────────────

def test_an_external_source_is_never_replaced_by_the_recording_identity(sdk):
    """The `:Source` of an externally-grounded write stays the EXTERNAL URL.

    The failure this prevents is the whole reason the parent issue exists: an
    agent records a fact it read at ``https://docs.stripe.com/api`` and the
    graph files the claim as though an agent session said it — which both
    corrupts Belief credibility (`#398`) and lets an agent's guess cite itself.
    The recorder must land as AUDIT metadata, in its own key, beside the source
    it does not own.
    """
    url = "https://docs.stripe.com/api"
    with rc.use_recording_context(_recording()):
        r = sdk.create_entity("point", "Stripe charges 2.9% + 30c per charge",
                              source={"url": url})
    assert r["node"].get("id"), r

    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (p:Point {id:$i})-[:extractedFrom]->(s:Source) "
        "RETURN s.url, s.sourceKind", params={"i": r["node"]["id"]}).result_set
    assert rows and rows[0][0] == url, (
        "the epistemic Source must be the external document the fact came "
        f"from, not the recorder (got {rows})")
    assert rows[0][1] != "agentSession", (
        "an agentSession Source was synthesized for an externally-grounded "
        "write — that is provenance laundering")

    # …and no agentSession Source was created at all by this write.
    sessions = proj.g.query(
        "MATCH (s:Source) WHERE s.sourceKind='agentSession' "
        "RETURN count(s)").result_set
    assert sessions[0][0] == 0, "an agentSession Source was minted by this write"

    # The recorder is present, as audit metadata, on the journal envelope.
    stamped = [e for e in _journal_lines(sdk)
               if e.get("recorded_by") and e.get("type") == "PointAdded"]
    assert stamped, (
        "the write was recorded with an active recording context but no "
        "journal line carries `recorded_by`")
    recorded = stamped[-1]["recorded_by"]
    assert recorded["harness"] == "pi" and recorded["model"] == "deepseek-v4-flash"
    assert recorded["transport"] == "mcp-http"


# ── 2. server ownership ────────────────────────────────────────────────────

def test_a_caller_cannot_write_the_audit_trail(sdk):
    """``recorded_by`` is server-owned: supplied by a caller it is STRIPPED.

    Same posture as `#2600`'s actor keys — strip and ignore, never a 4xx (the
    caller's write still lands; its forged attribution does not). An audit
    trail a caller can write answers a different question than "who recorded
    this".
    """
    with rc.use_recording_context(_recording(harness="pi")):
        r = sdk.create_entity(
            "point", "A claim", recorded_by={"harness": "forged"},
            recordedBy={"harness": "forged"})
    assert r["node"].get("id"), r

    proj = sdk._get_proj()
    props = proj.g.query(
        "MATCH (p:Point {id:$i}) RETURN p.recorded_by, p.recordedBy",
        params={"i": r["node"]["id"]}).result_set[0]
    assert props == [None, None], (
        "a caller-supplied recording claim reached the node — the audit trail "
        f"is not server-owned any more (got {props})")

    recorded = [e["recorded_by"] for e in _journal_lines(sdk)
                if e.get("type") == "PointAdded" and e.get("recorded_by")]
    assert recorded, "the server's own recording context was not stamped"
    assert recorded[-1]["harness"] == "pi", (
        "the caller's forged harness replaced the server's — strip-and-ignore "
        "must keep the SERVER's value")


# ── 3. additivity ──────────────────────────────────────────────────────────

def test_a_write_with_no_recording_identity_is_byte_identical(sdk, monkeypatch):
    """Nothing declares a recorder → no ``recorded_by`` key anywhere.

    This is the property that lets the feature land beside every existing
    journal test: an un-attributed write must not gain a key, an empty dict, or
    a placeholder. ``resolve()`` returning ``None`` (rather than an all-blank
    context) is what makes that true, so the assertion is on the artefact and
    not on the function.
    """
    for name in ("TORTOISE_HARNESS", "TORTOISE_CLIENT", "TORTOISE_MODEL",
                 "TORTOISE_SESSION_ID", "TORTOISE_CLIENT_VERSION",
                 "TORTOISE_TRANSPORT"):
        monkeypatch.delenv(name, raising=False)
    assert rc.current_recording_context() is None

    r = sdk.create_entity("point", "A claim with no recorder")
    assert r["node"].get("id"), r
    assert all("recorded_by" not in e for e in _journal_lines(sdk)), (
        "an un-attributed write gained a `recorded_by` key — journal bytes "
        "changed for writes that declare nothing")
    assert rc.resolve(actor_user_id="u-1") is None, (
        "an actor alone must not manufacture a recording context: it already "
        "has its own envelope home, so stamping it again changes every "
        "existing write for no new information")


# ── 4. capture + sanitization ──────────────────────────────────────────────

def test_capture_reads_what_is_declared_and_never_invents():
    """The two capture sources, and the sanitizer that bounds them.

    ``from_headers``/``from_env`` are the only inputs, and a request or process
    that declares nothing yields ``None`` — never a context of blanks. A value
    that arrives is stripped of control characters (a CR/LF in ``harness``
    would otherwise be able to forge a second journal line), collapsed and
    capped, so the audit trail stays one line per write.
    """
    assert rc.from_headers({}) is None
    assert rc.from_env({}) is None
    # ⛔ An AMBIENT header every HTTP client sends is not a declaration. The
    # first cut captured `User-Agent` as `client_version`, so `curl/8.5.0`
    # produced a recorded provenance claim and the additivity contract
    # ("no `X-Tortoise-*` header ⇒ nothing recorded") was false.
    assert rc.from_headers({"user-agent": "curl/8.5.0"}) is None
    assert rc.from_headers({"user-agent": "curl/8.5.0",
                            "accept": "*/*"}) is None
    assert rc.from_headers({"Mcp-Session-Id": "sess-1"}) is not None

    http = rc.from_headers({
        "X-Tortoise-Harness": "pi\n2026-01-01 FORGED-LINE",
        "X-Tortoise-Model": "deepseek-v4-flash",
        "Mcp-Session-Id": "sess-1",
    })
    assert http is not None
    recorded = http.to_dict()
    assert recorded["transport"] == "mcp-http"
    assert recorded["harness"] == "pi 2026-01-01 FORGED-LINE", (
        "control characters must be stripped, or one field can forge a "
        "journal line")
    assert "\n" not in json.dumps(recorded)
    assert recorded["model"] == "deepseek-v4-flash"
    assert recorded["mcp_session_id"] == "sess-1"

    stdio = rc.from_env({"TORTOISE_HARNESS": "claude-code",
                         "TORTOISE_MODEL": "m" * 500})
    assert stdio is not None
    env_recorded = stdio.to_dict()
    assert env_recorded["harness"] == "claude-code"
    assert len(env_recorded["model"]) == rc.MAX_FIELD_CHARS, (
        "a captured field must be bounded — an unbounded caller string rides "
        "every journal line of the tenant")
    assert env_recorded["transport"] == "sdk"   # nothing declared a transport

    round_trip = rc.parse_recorded_by(json.dumps(env_recorded))
    assert round_trip == env_recorded
    assert rc.parse_recorded_by("not json") is None
    assert rc.parse_recorded_by(None) is None


# ── 5. the legacy Object lane does not silently swallow the moved kind ─────

def test_the_legacy_object_lane_reports_a_kind_that_moved_to_subject(caplog):
    """A legacy transcript naming `agent` is REPAIRED **and reported**.

    `tortoise/extractor.py`'s Phase-2 conversation stage writes Objects only and
    validates its `objectKind` against a closed vocabulary. After #15707 moved
    `agent` onto the Subject axis, that lane can no longer carry the kind — which
    is correct — but folding it into the same silent `other` bucket as a
    model-invented kind is not: every such mention is a real entity the modern
    tree files as a `:Subject`, and nothing else in that path says so. The
    repair stays (a silent relabel onto another LABEL would be the #2489 class),
    and the degradation is logged once.
    """
    import logging

    from tortoise import extractor as legacy

    legacy._warned_moved_kinds.clear()
    with caplog.at_level(logging.WARNING, logger="tortoise.extractor"):
        assert legacy._normalize_object_kind("agent") == "other"
        assert legacy._normalize_object_kind("AGENT") == "other"
    warnings = [r for r in caplog.records if "SUBJECT kind" in r.getMessage()]
    assert len(warnings) == 1, (
        "the moved kind must be reported — and reported ONCE per process, "
        f"not on every mention (got {len(warnings)})")
    assert "create_subject" in warnings[0].getMessage()

    # A kind that never existed is a different thing and stays quiet: the
    # closed-vocab repair is not a provenance event.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="tortoise.extractor"):
        assert legacy._normalize_object_kind("hologram") == "other"
    assert not [r for r in caplog.records if "SUBJECT kind" in r.getMessage()]

    # The warning exists because the INSTRUCTION and the closed vocab disagreed:
    # the conversation prompt listed `agents` among the OBJECT entities the model
    # should extract, so the model named a kind this lane then had to repair.
    # The instruction must stop asking for it, or the repair keeps firing.
    # Assert the WORD, not the `agents,` spelling: a reflow (`skills, agents and`)
    # would slip past a comma-keyed pin while still soliciting the kind.
    assert "agents" not in legacy._ENTITY_CONV_SYS, (
        "the conversation prompt still lists `agents` among the OBJECT entities "
        "to extract — the lane cannot carry that kind any more")
