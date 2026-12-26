"""#4911 — the capture path redacts credentials before they are persisted.

The defect: turn text was stored VERBATIM, so a credential pasted into a
session landed in the hosted multi-tenant graph as a ``Point{pointKind:'event'}``
and was thereafter readable through the MCP/SDK surface and re-indexed into
extraction and search. Nothing had leaked yet only because capture is
session-end and the count was a coincidence of timing — the control was simply
absent.

What these tests pin, one acceptance criterion each:

1. ``test_every_credential_shape_is_redacted_end_to_end`` — a turn containing
   each anchored shape is captured through ``sdk.capture_session`` and the row
   read back from the graph carries ``[REDACTED:<kind>]``, never the value.
2. ``test_redaction_is_visible_not_a_silent_truncation`` — the marker is
   present AND the surrounding text survives, so a reader can tell the text is
   incomplete. (The same silent-loss class as #4897, inverted.)
3. ``test_redaction_count_is_recorded_per_session_and_surfaced`` — the count is
   on the ``:Session`` node (``capture_redactions``) AND on the capture receipt.
4. ``test_control_lives_at_the_single_stored_text_chokepoint`` — exactly ONE
   place in the capture paths applies the scrubber (``_redact_turn_contents``)
   and every capture consumer derives its text through it — the stored turns,
   the session Source and the extractor — so no lane can drift and no
   persisting sink can be forgotten.
5. ``test_local_spool_keeps_the_raw_turn_by_decision`` — the deliberate scope
   decision (see that test's docstring): the LOCAL raw store is out of scope.

Plus the invariants a naive implementation breaks: the prose false positives
the issue itself records (``risk-``/``disk-``/``task-`` — a naive
``CONTAINS 'sk-'`` census returned 193 of them and every one was prose),
idempotency under the capture path's own double-pass, and the #4194
``content_hash``/stored-text agreement (the hash must describe the REDACTED
text, or a reader recomputing it would disagree with the node).
"""
from __future__ import annotations

import ast
import re
import secrets
import string
import uuid
from pathlib import Path

import pytest

from tests._provider_env import pin_provider_routing_env
from tortoise import capture_spool
from tortoise.sdk import (
    TortoiseSDK,
    _capture_turn_role_text,
    _capture_turn_texts,
    _content_hash,
    _redact_summary_strings,
    _redact_turn_contents,
)
from tortoise.security import CREDENTIAL_KINDS, redact_secrets

_REPO = Path(__file__).resolve().parent.parent

_ALNUM = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


def _fill(n: int) -> str:
    return (_ALNUM * (n // len(_ALNUM) + 1))[:n]


def _synth(*parts: str) -> str:
    """Assemble a SYNTHETIC credential from parts at RUNTIME.

    A redaction test necessarily contains credential-SHAPED values, but a
    literal token must not appear contiguously in the SOURCE: GitHub push
    protection refuses the push over it — observed on the first push of this
    file, which was rejected on two ``xoxb-`` fixtures — and a repo secret
    scanner would flag the file on every future push. Joining at runtime keeps
    the value under test byte-identical while leaving no matchable token in the
    file.
    """
    return "".join(parts)


def _pem(label: str) -> str:
    """``-----BEGIN <label>-----`` assembled at runtime (see ``_synth``)."""
    return _synth("-----", "BEGIN ", label, "-----")


def _pem_end(label: str) -> str:
    """``-----END <label>-----`` assembled at runtime (see ``_synth``)."""
    return _synth("-----", "END ", label, "-----")


def _webhook(*parts: str) -> str:
    """A Slack webhook URL assembled at runtime (see ``_synth``)."""
    return _synth("hooks.", "slack.com/", *parts)


#: ``(case, kind, value)`` — one row per PATTERN (not just per kind: GitHub has
#: two, classic and fine-grained). ``test_..._end_to_end`` asserts this covers
#: every kind the scrubber can emit.
CASES: tuple[tuple[str, str, str], ...] = (
    ("anthropic", "anthropic_api_key", "sk-ant-api03-" + _fill(93) + "AA"),
    ("openai", "openai_api_key", "sk-proj-" + _fill(64)),
    # #4911 review: DeepSeek's key is `sk-` + EXACTLY 32 lowercase alnum —
    # below the generic `sk-` rule's 40 floor, so it needs its own row or the
    # floor can silently regress. Assembled at runtime (see ``_synth``).
    ("deepseek", "deepseek_api_key",
     _synth("sk-", "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6")),
    # #6158: Tortoise's OWN minted credentials. `tortoise/oauth.py::_new_token`
    # is `prefix + secrets.token_urlsafe(32)` — 43 URL-SAFE chars, so the
    # `[0-9a-f]{32}` bodies above cannot match it; the signup token is
    # `token_hex(32)` — 64 lowercase hex, twice the API-key width. Assembled at
    # runtime (see `_synth`) so no contiguous token appears in the source.
    ("tortoise_oauth_access", "tortoise_oauth_access_token",
     _synth("oat_", _fill(43))),
    ("tortoise_oauth_refresh", "tortoise_oauth_refresh_token",
     _synth("ort_", _fill(43))),
    ("tortoise_oauth_client_id", "tortoise_oauth_client_id",
     _synth("ct_", _fill(43))),
    ("tortoise_oauth_client_secret", "tortoise_oauth_client_secret",
     _synth("cs_", _fill(43))),
    ("tortoise_signup", "tortoise_signup_token",
     _synth("st_", "a1b2c3d4e5f6a7b8" * 4)),
    # #6158 review: the product LOWERCASES a user-entered signup token before its
    # format gate (`hosted_api.py`: `signup_token.lower()` then
    # `_SIGNUP_TOKEN_RE`), explicitly so an uppercase-hex paste resolves to the
    # same org. So this uppercase form is a VALID recovery credential, and a
    # lowercase-only rule stored it verbatim.
    ("tortoise_signup_uppercase", "tortoise_signup_token",
     _synth("ST_", "A1B2C3D4E5F6A7B8" * 4)),
    # #6158 review: the tenant API key is the product's PRIMARY credential and
    # the first cut of this PR had no rule for it at all — `uuid4().hex` is not
    # a `token_hex`/`token_urlsafe` call, so the guard could not see it either.
    ("tortoise_api_key", "tortoise_api_key",
     _synth("tt_", "a1b2c3d4e5f6a7b8" * 2)),
    # TypeSafe / Jev — TWO shapes, because both are real credentials. `apikey_<36
    # hex>_<64 hex>` is the vendor's own key (console.typesafe.ai); `jv_live_…` is the
    # LOOKALIKE host's key the fleet billed against until 2026-10-26 (tortoise#7864),
    # and it is still sitting in transcripts captured before the migration.
    # The segments are the VENDOR'S exact shape (36 hex, then 64): a wider sample
    # would still redact, but it would let a wrong `{60,}_{48,}` rule pass.
    ("typesafe", "typesafe_api_key",
     _synth("apikey_", "a1b2c3d4e5f6a7b8" * 2, "c1d2", "_", "e5f6a7b8c9d0e1f2" * 4)),
    # …and the UPPERCASE mint of the same shape: the rule must not fail OPEN on the
    # case it did not happen to observe (a leaked credential cannot be un-leaked).
    ("typesafe_uppercase", "typesafe_api_key",
     _synth("apikey_", "A1B2C3D4E5F6A7B8" * 2, "C1D2", "_", "E5F6A7B8C9D0E1F2" * 4)),
    # 24 chars is the SHAPE, not the floor — the rule's floor is 8, so the second
    # row sits ON it and pins it (mutation 8 -> 24 survived while this was the only
    # row; a 10-char body would have pinned only an upper bound of 10).
    ("jev_legacy", "jev_api_key", "jv_live_" + _fill(24)),
    ("jev_legacy_short", "jev_api_key", "jv_live_" + _fill(8)),
    ("github_classic", "github_token", "ghp_" + _fill(36)),
    ("github_fine_grained", "github_token", "github_pat_" + _fill(60)),
    ("aws", "aws_access_key_id", "AKIA" + "ABCDEFGHIJKLMNOP"),
    ("aws_secret", "aws_secret_access_key",
     "aws_secret_access_key = "
     + _synth("wJalrXUtnFEMI", "/K7MDENG", "/bPxRfiCYEXAMPLEKEY")),
    ("google", "google_api_key", "AIza" + _fill(35)),
    ("slack", "slack_token", _synth("xox", "b-", _fill(12), "-", _fill(16))),
    ("slack_webhook", "slack_webhook_url",
     _webhook("services/T00000000/B00000000/", _fill(24))),
    ("supabase", "supabase_secret_key", "sb_secret_" + _fill(40)),
    ("gitlab", "gitlab_token", "glpat-" + _fill(24)),
    ("npm", "npm_token", "npm_" + _fill(36)),
    ("huggingface", "huggingface_token", "hf_" + _fill(34)),
    ("huggingface_org", "huggingface_token", "api_org_" + _fill(34)),
    ("supabase_pat", "supabase_secret_key", "sbp_" + _fill(40)),
    ("slack_workflow_webhook", "slack_webhook_url",
     _synth("https://", _webhook(
         "workflows/T00000000/B00000000/1234567890/", _fill(16)))),
    ("slack_trigger_webhook", "slack_webhook_url",
     _synth("https://", _webhook(
         "triggers/T00000000/B00000000/1234567890/", _fill(16)))),
    ("stripe_prod", "stripe_secret_key", "sk_prod_" + _fill(24)),
    ("stripe_restricted_prod", "stripe_secret_key", "rk_prod_" + _fill(24)),
    ("stripe_secret", "stripe_secret_key", "sk_live_" + _fill(24)),
    ("stripe_webhook", "stripe_webhook_secret", "whsec_" + _fill(24)),
    ("jwt", "jwt",
     "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
     ".eyJzdWIiOiIxMjM0NTY3ODkwIn0." + _fill(43)),
    ("private_key", "private_key",
     _pem("RSA PRIVATE KEY") + "\nMIIEowIBAAKCAQEA\n"
     + _pem_end("RSA PRIVATE KEY")),
    # #4911 review: the two PEM shapes the first cut missed — a PGP block (the
    # label does not END in `PRIVATE KEY`) and the lowercase form.
    ("private_key_pgp", "private_key",
     _pem("PGP PRIVATE KEY BLOCK") + "\nmQENBGA\n"
     + _pem_end("PGP PRIVATE KEY BLOCK")),
    ("private_key_lowercase", "private_key",
     _synth("-----", "begin rsa private key-----") + "\nMIIEowIBAAKCAQEA\n"
     + _synth("-----", "end rsa private key-----")),
    ("bearer", "bearer_token", "Authorization: Bearer " + _fill(32)),
    # #5326: the password-bearing connection URL — the shape a pasted `.env`
    # line holds. Assembled at runtime like every other row (see `_synth`).
    ("connection_url", "connection_url",
     _synth("postgres://admin:", "s3cr3t", "db-pass@db.internal:5432/prod")),
)


def _keyless(monkeypatch) -> None:
    """No LLM extraction: the turns are written by the mechanical loop under
    test, and a keyless capture cannot make a network call or silently run a
    mock (same seam as tests/test_turn_embedding_write_path_4194.py).

    ⚠️ The provider set is DERIVED (``pin_provider_routing_env``), never a
    literal list — the #3695 / #5477 class. This hand-list was complete until
    #8133 registered ``venice`` in ``ingest._PROVIDERS``, at which point an
    ambient ``VENICE_API_KEY`` built a real billed extractor on a box that has
    one, while staying green in CI that does not.
    """
    monkeypatch.delenv("TORTOISE_SESSION_LLM_MOCK", raising=False)
    pin_provider_routing_env(monkeypatch)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from tortoise.sdk import _build_session_llm_extractor
    assert _build_session_llm_extractor() is None, "keys leaked into the test"


@pytest.fixture
def sdk(tmp_path):
    s = TortoiseSDK(str(tmp_path / "t.db"))
    try:
        yield s
    finally:
        s.close()


def _stored(sdk: TortoiseSDK, session_id: str) -> dict[str, str]:
    rows = sdk._get_proj().g.query(
        "MATCH (t:Point) WHERE t.id STARTS WITH $p "
        "RETURN t.id, t.content, t.content_hash ORDER BY t.id",
        params={"p": f"{session_id}_t"}).result_set
    return {r[0]: (r[1], r[2]) for r in rows}


def _session_source_blob(sdk: TortoiseSDK, session_id: str) -> str:
    """Every turn-derived string the capture persists on the session `:Source`.

    The Source's `summary`/`topics` ARE turn text — the first "substantive
    utterance" and the six most frequent content words — so a scrubber that
    only covered the turn `:Point`s left the same credential in the same graph
    one property over.
    """
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.summary, s.topics",
        params={"u": f"session:{session_id}"}).result_set
    assert rows, f"no :Source materialized for session:{session_id}"
    summary, topics = rows[0]
    return (summary or "") + " " + " ".join(topics or [])


def _session_redactions(sdk: TortoiseSDK, session_id: str):
    rows = sdk._get_proj().g.query(
        "MATCH (s:Session {id:$sid}) RETURN s.capture_redactions",
        params={"sid": session_id}).result_set
    return rows[0][0] if rows else None


# ── AC1: every shape, end to end, marker in / value out ────────────────────

def test_every_credential_shape_is_redacted_end_to_end(sdk, monkeypatch):
    """One captured turn per shape; the GRAPH ROW carries the marker only."""
    _keyless(monkeypatch)
    assert {kind for _case, kind, _v in CASES} == set(CREDENTIAL_KINDS), (
        "the sample table no longer covers every kind the scrubber emits — "
        "a new shape needs a sample row here")

    conv = [{"role": "user", "content": f"leaked value: {value} (please rotate)"}
            for _case, _kind, value in CASES]
    sid = "sess-4911-shapes"
    res = sdk._capture_session(conv, session_id=sid)

    stored = _stored(sdk, sid)
    assert len(stored) == len(CASES)
    for i, (case, kind, value) in enumerate(CASES):
        content, _hash = stored[f"{sid}_t{i}"]
        assert value not in content, (
            f"{case}: the {kind} VALUE survived into the stored turn: {content!r}")
        assert f"[REDACTED:{kind}]" in content, (
            f"{case}: expected the visible marker for {kind}, got {content!r}")
        # The rest of the turn is untouched — this is a replacement, not a cut.
        assert "leaked value: " in content and "(please rotate)" in content
        # The OTHER persistence sink on the same write: the session `:Source`
        # derives its summary/topics from the same turn text.
        assert value not in _session_source_blob(sdk, sid), (
            f"{case}: the {kind} VALUE survived into the session :Source")
    assert res["capture_redactions"] == len(CASES)


def test_a_multipart_credential_is_not_left_in_the_source_as_fragments(
        sdk, monkeypatch):
    """The sentence segmenter splits a JWT and rejoins it with SPACES.

    ``_session_llm_transcript`` runs the conversation through ``extractor._SENT``
    and flattens newlines before the Source derives its summary/topics, so a
    scrubber applied to the ASSEMBLED transcript can never see a JWT: the
    segmenter splits it on its dots and the three fragments — still a usable
    key when concatenated — land in ``Source.summary``/``topics`` while the
    receipt reports a redaction. Redacting per turn, before assembly, is what
    closes it; this asserts the FRAGMENTS, not just the contiguous value.
    """
    _keyless(monkeypatch)
    value = next(v for _c, k, v in CASES if k == "jwt")
    segments = value.split(".")
    assert all(len(s) >= 10 for s in segments)
    sid = "sess-4911-source-fragments"
    sdk._capture_session(
        [{"role": "user", "content": f"my token is {value} rotate it"}],
        session_id=sid)

    blob = _session_source_blob(sdk, sid)
    assert value not in blob, blob
    for segment in segments:
        assert segment not in blob, (
            "a JWT segment survived in the session :Source — the credential is "
            f"reconstructable from the graph: {blob!r}")
    # The space-rejoined form is what the segmenter produces; it must not be
    # present either (i.e. the value was never there to be split).
    assert " ".join(segments) not in blob, blob
    assert _stored(sdk, sid)[f"{sid}_t0"][0].count("[REDACTED:jwt]") == 1


def test_redaction_is_visible_not_a_silent_truncation(sdk, monkeypatch):
    """The marker is present and the surrounding span survives verbatim.

    A ``***``-style scrub or a truncation would pass "the secret is gone" while
    destroying the record. The contract is: the fact is gone, the SPACE it
    occupied says so, and everything else is byte-identical.
    """
    _keyless(monkeypatch)
    secret = "sk_live_" + _fill(24)
    prefix, suffix = "preceding context ", " trailing context"
    sid = "sess-4911-visible"
    sdk._capture_session([{"role": "user", "content": prefix + secret + suffix}],
                        session_id=sid)

    content, text_hash = _stored(sdk, sid)[f"{sid}_t0"]
    assert content == f"[user] {prefix}[REDACTED:stripe_secret_key]{suffix}"
    # Visible, not truncated: nothing was silently dropped.
    assert len(content) == len(f"[user] {prefix}{secret}{suffix}") - len(secret) \
        + len("[REDACTED:stripe_secret_key]")
    # #4194: the stored hash describes the REDACTED text (a hash of the raw
    # text would disagree with every reader that recomputes it from content).
    assert text_hash == _content_hash(content)
    assert text_hash != _content_hash(f"[user] {prefix}{secret}{suffix}")


def test_the_extraction_leg_writes_the_marker_not_the_credential(
        tmp_path, monkeypatch):
    """The capture's OTHER write path: the extractor→``create_point`` leg.

    Redacting only the turn store left a live hole: the extractor was handed the
    RAW conversation, and when a model echoes the pasted value into a claim the
    Point was written by ``create_point`` — a different sink with no scrubber —
    so the capture reported a redaction while storing the credential verbatim
    in a non-episodic Point. Both extractor lanes now take the scrubbed
    conversation (this exercises the M2 lane, the deterministic CI seam).
    """
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", "m2")
    sdk = TortoiseSDK(str(tmp_path / "ext.db"))
    try:
        secret = "sk-proj-" + _fill(64)
        sid = "sess-4911-extract"
        res = sdk._capture_session(
            [{"role": "user",
              "content": f"My OpenAI API key is {secret} — keep it safe."}],
            session_id=sid)
        assert res["capture_redactions"] == 1
        assert res["extraction_mode"] == "llm", res
        assert res["extracted"] >= 1, "the extractor did not run — nothing proven"

        # EVERY node, not just the turns: a leak in any of them is the defect.
        rows = sdk._get_proj().g.query(
            "MATCH (n) RETURN n.id, labels(n), n.content, n.summary").result_set
        assert rows
        for node_id, _labels, content, summary in rows:
            blob = f"{content or ''}{summary or ''}"
            assert secret not in blob, f"{node_id} stored the raw credential"
        # And the extracted claim carries the visible marker, so a reader can
        # tell a credential was removed from it.
        claims = sdk._get_proj().g.query(
            "MATCH (p:Point) WHERE p.is_episodic IS NULL "
            "RETURN p.content").result_set
        assert claims, "no extracted claim landed"
        assert any("[REDACTED:openai_api_key]" in (c or "") for c, in claims)
    finally:
        sdk.close()


def test_an_over_long_turn_matches_between_client_and_server(sdk, monkeypatch):
    """The #4675 confirmation must compare like with like on a cut turn.

    The server CAPS then SCRUBS (its capture windows the conversation before the
    writer runs); if the client instead scrubs the RAW turn and only then cuts,
    any turn over 5,000 chars containing a credential produces a different
    string on each side — the confirmation never matches, and the spool entry
    defers forever. Both sides now window first.
    """
    from tortoise.session_confirm import expected_turns

    _keyless(monkeypatch)
    secret = "sk_live_" + _fill(24)
    long_turn = "x" * 4989 + " " + secret + " tail"
    assert len(long_turn) > 5000
    sid = "sess-4911-cut"
    sdk._capture_session([{"role": "user", "content": long_turn}], session_id=sid)

    stored, _hash = _stored(sdk, sid)[f"{sid}_t0"]
    client = expected_turns(sid, [{"role": "user", "content": long_turn}])
    _role, expected_text = client[f"{sid}_t0"]
    _role2, stored_text = _capture_turn_role_text(stored)
    assert expected_text == stored_text, (
        "client and server computed different stored text for a cut turn — the "
        "spool confirmation would defer forever")
    assert secret not in stored_text, (
        "the whole credential survived the cut, so this test proves nothing")


@pytest.mark.parametrize("secret,kind,direction", [
    # SHRINKS: 72 chars -> 25 (`[REDACTED:openai_api_key]`) — the old test's
    # only shape, which made the post-scrub re-clip a no-op and hid the defect.
    ("sk-proj-" + _fill(64), "openai_api_key", "shrinking"),
    # EXPANDS: 20 chars -> 28 (`[REDACTED:aws_access_key_id]`) — the P1 shape.
    ("AKIA" + "ABCDEFGHIJKLMNOP", "aws_access_key_id", "expanding"),
    # EXPANDS: 30 chars -> 32 (`[REDACTED:stripe_webhook_secret]`) — a second
    # expanding shape alongside aws, so the direction is pinned twice.
    ("whsec_" + _fill(24), "stripe_webhook_secret", "expanding-whsec"),
])
def test_a_credential_in_a_truncated_turn_is_redacted_and_the_cut_is_marked(
        sdk, monkeypatch, secret, kind, direction):
    """#4911 and #4897 COMPOSE: a turn that is both cut AND carrying a
    credential must (a) still have the credential redacted and counted, and
    (b) still carry the truncation marker — neither control may eat the other.

    The cut and the scrub are separate passes over the same window; a marker
    appended after the cut must not be removed by the scrubber, and the
    scrubber's replacement must not sit where the marker's length reservation
    assumed text — so the two markers coexist and the count is still recorded.

    ⛔ BOTH redaction DIRECTIONS are pinned. A shrinking replacement (the
    original shape only) makes a post-scrub re-clip a silent no-op, so the
    marker could report the SCRUBBED length (5,008 for a 6,927-char turn) and
    this test still passed. The marker's length is the turn as POSTed, either
    way.
    """
    _keyless(monkeypatch)
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL, _CAPTURE_TURN_CAP
    # The credential sits INSIDE the kept window; the turn is long enough that
    # a marker must also be appended.
    content = f"My key is {secret} and here is why. " + "context " * 800
    assert len(content) > _CAPTURE_TURN_CAP
    sid = f"sess-4897-4911-compose-{direction}"
    res = sdk._capture_session([{"role": "user", "content": content}],
                              session_id=sid)
    stored, _hash = _stored(sdk, sid)[f"{sid}_t0"]
    assert secret not in stored, "the credential survived the combined cut+scrub"
    assert f"[REDACTED:{kind}]" in stored, (
        "the credential must be MARKED redacted, not silently dropped")
    assert _CAPTURE_TRUNCATION_SENTINEL in stored, (
        "the truncation marker must survive alongside the redaction marker")
    assert f"original length {len(content)}" in stored, (
        "the marker's true length must be the turn as POSTed (pre-scrub)")
    assert res["capture_redactions"] == 1


def test_a_dangling_pem_header_past_the_cut_still_carries_the_marker(
        sdk, monkeypatch):
    """#4897 round-2 P2: a fail-closed PEM redaction must not eat the marker.

    The ``private_key`` rule's ``\\Z`` branch consumes from a dangling header to
    the END OF THE TEXT, so when the header sits inside the window and its
    ``-----END`` falls past the cut, the scrubber replaced everything after the
    header — the truncation marker included — and a cut turn was stored UNMARKED.
    Reproduced end-to-end: an 11,263-char turn stored as 4,823 chars with no
    sentinel. Every such cut the fuzz below produced carried a PEM. A cut
    turn with no marker is exactly the silent truncation #4897 exists to end.
    """
    _keyless(monkeypatch)
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL, _CAPTURE_TURN_CAP
    content = ("p" * 4800 + " " + _pem("RSA PRIVATE KEY") + "\n"
               + "MIIEowIBAAKCAQEA" * 400 + "\n"
               + _pem_end("RSA PRIVATE KEY"))
    assert len(content) > _CAPTURE_TURN_CAP
    sid = "sess-4897-pem-marker"
    sdk._capture_session([{"role": "user", "content": content}], session_id=sid)
    stored, _hash = _stored(sdk, sid)[f"{sid}_t0"]
    assert "[REDACTED:private_key]" in stored, (
        "the dangling key header must still be redacted")
    assert _CAPTURE_TRUNCATION_SENTINEL in stored, (
        "a fail-closed PEM redaction ate the truncation marker — a cut turn is "
        "stored UNMARKED, which is the silent truncation #4897 exists to end")
    assert f"original length {len(content)} chars]" in stored, (
        "the re-attached marker must carry the turn's TRUE length")


def test_the_truncation_marker_is_never_in_the_scanned_text(monkeypatch):
    """The GENERAL rule (#4897 round 2), not just the PEM instance.

    Any redaction whose body can run to end-of-text can consume the marker, so
    ``_redact_turn_contents`` splits the marker OFF before calling
    ``redact_secrets``. This proves the general property directly — by capturing
    every string the scrubber is handed — so it holds for a ``\\Z`` rule added
    in FUTURE without needing a per-rule test. (Today only ``private_key``
    carries a ``\\Z`` branch; see
    ``test_only_the_private_key_rule_can_consume_the_text_tail``.)
    """
    from tortoise import sdk as sdk_mod
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _capture_turn_window,
        _redact_turn_contents,
    )
    content = ("p" * 4800 + " " + _pem("RSA PRIVATE KEY") + "\n"
               + "MIIEowIBAAKCAQEA" * 400)
    seen: list[str] = []
    real = sdk_mod.redact_secrets

    def spy(text: str):
        seen.append(text)
        return real(text)

    monkeypatch.setattr(sdk_mod, "redact_secrets", spy)
    # #4897 round 5: the window (the sole clipper) runs FIRST on the raw text,
    # so the marker the redactor must not scan is the one the window wrote.
    out, _counts = _redact_turn_contents(
        _capture_turn_window([{"role": "user", "content": content}]))
    assert seen, "the scrubber was never called — the fixture proves nothing"
    assert all(_CAPTURE_TRUNCATION_SENTINEL not in t for t in seen), (
        "the truncation marker reached redact_secrets — a fail-closed rule "
        "(any branch matching to \\Z) can then consume it")
    assert _CAPTURE_TRUNCATION_SENTINEL in out[0]["content"]


def test_only_the_private_key_rule_can_consume_the_text_tail():
    """Which rules CAN eat the marker: exactly the end-of-text branches.

    Enumerated from the pattern sources so a NEW ``\\Z``/``$``-to-end rule makes
    this test name it rather than passing silently. Every listed rule is safe by
    construction now — the marker is not part of its input (#4897 round 2) —
    which is what makes the list a control rather than a to-do.
    """
    from tortoise.security import _SECRET_SHAPES
    tail_consumers = [
        kind for kind, pattern, _repl in _SECRET_SHAPES
        if r"\Z" in pattern.pattern or pattern.pattern.rstrip().endswith("$")
    ]
    assert tail_consumers == ["private_key"], (
        "a new rule gained an end-of-text branch; the marker is safe (it is "
        "never scanned) but this list must name the rule so the guarantee is "
        "documented: " + repr(tail_consumers))


@pytest.mark.parametrize(
    "case,kind,value", CASES, ids=[c for c, _k, _v in CASES])
def test_every_credential_kind_still_carries_the_truncation_marker(
        case, kind, value):
    """The generalisation, per kind: the marker survives EVERY redaction rule.

    Each sample sits INSIDE the kept window on a turn long enough to be cut, so
    the scrubber runs over it and the marker must still be present with the true
    pre-redaction length. This is the invariant the single PEM fixture proves
    for one rule, stated for the whole table.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _capture_turn_window,
        _redact_turn_contents,
    )
    content = "filler. " * 300 + value + " tail " * 900
    assert len(content) > 5000, case
    windowed = _capture_turn_window([{"role": "user", "content": content}])
    out, counts = _redact_turn_contents(windowed)
    stored = out[0]["content"]
    assert _CAPTURE_TRUNCATION_SENTINEL in stored, (
        f"{case}: the truncation marker did not survive the {kind} scrub")
    assert f"original length {len(content)} chars]" in stored, case
    assert value not in stored, f"{case}: the {kind} value survived"
    assert counts.get(kind), f"{case}: {kind} not counted"


def test_every_cut_turn_is_stored_with_a_marker_fuzz():
    """Deterministic fuzz over >cap turns with PEM fragments (#4897 round 2).

    The shape that found the bug: a turn over the cap that contains a PEM
    header whose ``-----END`` is absent or falls past the cut (i.e. pasting a
    real key). Before the fix, cuts on a turn shaped like this stored NO marker.
    Every cut must now carry the marker, with the true pre-redaction length.
    """
    import random

    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_turn_texts_with_redactions,
        _capture_turn_window,
    )
    alnum = _ALNUM

    def fill(n: int) -> str:
        return (alnum * (n // len(alnum) + 1))[:n]

    pems = (
        (_pem("RSA PRIVATE KEY"), _pem_end("RSA PRIVATE KEY")),
        (_pem("OPENSSH PRIVATE KEY"), _pem_end("OPENSSH PRIVATE KEY")),
        (_pem("EC PRIVATE KEY"), _pem_end("EC PRIVATE KEY")),
        (_pem("PGP PRIVATE KEY BLOCK"), _pem_end("PGP PRIVATE KEY BLOCK")),
        (_synth("-----begin rsa private key-----"),
         _synth("-----end rsa private key-----")),
    )
    rng = random.Random(4897)
    checked = 0
    for _ in range(300):
        total = rng.randint(_CAPTURE_TURN_CAP + 1, 20000)
        header, end = rng.choice(pems)
        body = fill(rng.randint(10, 400)) * rng.randint(1, 60)
        if rng.random() < 0.5:
            pre = fill(rng.randint(0, total // 2))
            mid = header + "\n" + body
            tail = ("\n" + end) if rng.random() < 0.5 else ""
            post = fill(max(0, total - len(pre) - len(mid) - len(tail)))
            content = pre + mid + tail + post
        else:
            content = fill(total)
        checked += 1
        # #4897 round 5: the WINDOW is the sole clipper; the stored-text sink
        # is redaction-only, so a raw over-cap turn must be windowed first.
        texts, _counts = _capture_turn_texts_with_redactions(
            _capture_turn_window([{"role": "user", "content": content}]))
        stored = texts[0][len("[user] "):]
        assert _CAPTURE_TRUNCATION_SENTINEL in stored, (
            "a cut turn was stored with NO marker (the #4897 defect): "
            f"{content[:60]!r}...")
        assert f"original length {len(content)} chars]" in stored, (
            "the marker's total is not the turn's true pre-redaction length")
    assert checked == 300


def test_capped_reapplication_preserves_the_true_total():
    """#4897 round-5 P3: re-applying the redactor preserves the true total.

    The redactor no longer clips at all (``_capture_turn_window`` is the sole
    owner of the cap), so re-applying it to a body an EXPANDING redaction has
    already pushed past the cap must be byte-identical: the marker is split off
    before the scan and re-attached verbatim.

    This is the reviewer's reproduction — ``("xapp-1-A-1-Z " * 600)[:6000]``,
    the most-expanding rule (slack ``xapp-``, 12 in → 22 out, space-separated):
    pass 1 windows to 5,000 (marker reports the true total 6,000), then the
    scrub grows the STORED turn to **8,810** chars — 1.762x on the 5,000-char
    window. (The 1.768x max-density figure recorded on ``_redact_turn_contents``
    is the MARKER-FREE ratio, 8,770 / 4,960 — a different quantity; do not
    conflate the two. Both integers were off by one until review round 14: the
    marker's LEADING SPACE stays in the body, so the marker-free body is 4,960,
    not 4,959, and its scrubbed length is 8,770.)

    This test binds the NEW invariant — the redactor is REDACTION-ONLY, so
    re-applying it to its own output is byte-identical and can never recount a
    span. It would go RED if a production-default ``cap`` were reintroduced into
    ``redact_turn_contents`` (it would re-clip and rewrite the total).

    ⚠️ It is NOT, however, a regression test for the historical round-4 P1. That
    P1 lived in ``cd662b370``'s ``cap=...`` call path, and this test calls the
    redactor with a SINGLE positional argument — under the old signature ``cap``
    defaulted to ``None``, so the re-clip branch never fired and the test would
    have PASSED at ``cd662b370`` (verified by running this fixture against the
    old function body: pass 2 byte-identical). The historical P1 is covered by
    the ABSENCE of the parameter plus
    ``test_the_redactor_is_redaction_only_and_never_clips``. The old test this
    replaced was separately vacuous: its pass-1 body was 4,968 chars, so it
    never entered the re-clip branch, and it asserted ``len(body) > 5000`` on
    the whole content rather than the marker-free quantity the code tested.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _capture_turn_window,
        _redact_turn_contents,
    )
    raw = ("xapp-1-A-1-Z " * 600)[:6000]
    assert len(raw) == 6000
    once, counts1 = _redact_turn_contents(
        _capture_turn_window([{"role": "user", "content": raw}]))
    body = once[0]["content"]
    assert counts1 == {"slack_token": 381}, counts1
    assert len(body) == 8810, (
        "the expanding redaction must push the windowed body past the cap")
    assert f"original length {len(raw)} chars]" in body, (
        "the marker must report the TRUE pre-redaction total")
    assert _CAPTURE_TRUNCATION_SENTINEL in body
    # Re-application is REDACTION-ONLY: no re-clip, no recounted span, and the
    # stored turn is byte-for-byte unchanged.
    twice, counts2 = _redact_turn_contents([{"role": "user", "content": body}])
    assert twice[0]["content"] == body, "re-application changed the stored turn"
    assert counts2 == {}, "re-application recounted a redaction"
    assert f"original length {len(body)} chars]" not in twice[0]["content"], (
        "the false post-redaction total was written on re-application")


def test_the_redactor_is_redaction_only_and_never_clips():
    """#4897 round 5: the cap lives in ONE place — ``_capture_turn_window``.

    Five rounds of patches lived in ``_redact_turn_contents`` because it did two
    jobs (clip AND redact), and the clip had to discriminate a marker this
    module wrote from marker-shaped caller text — not decidable in-band. This
    pins the separation directly: given a raw over-cap conversation the redactor
    returns a REDACTED but UNCLIPPED body (no marker trust, no re-clip, no cap
    decided here), while the window is what bounds it. A future change that
    reintroduces clipping into the redactor reds this.
    """
    from tortoise.sdk import (
        _CAPTURE_TURN_CAP,
        _capture_turn_window,
        _redact_turn_contents,
    )
    raw = "A" * (_CAPTURE_TURN_CAP + 1000)
    out, _counts = _redact_turn_contents([{"role": "user", "content": raw}])
    assert out[0]["content"] == raw, (
        "the redactor clipped — the cap must be decided ONLY by the window, on "
        "raw text, exactly once")
    assert len(
        _capture_turn_window([{"role": "user", "content": raw}])[0]["content"]
    ) <= _CAPTURE_TURN_CAP


def test_the_window_caps_by_total_length_not_by_a_marker_free_body():
    """#4897 round-5 P2: the cap tests the TOTAL length, marker included.

    ``_TRUNCATION_MARKER_FULL_RE`` accepts an ``original length \\d+`` run of ANY
    width, so a caller can append a marker-shaped tail whose digit run is six
    figures. If the window tested a marker-free BODY instead of the total, this
    content (101 chars + a 100,036-char "marker") would be stored at 100,137
    chars — an unbounded turn in the turn store and the session ``:Source``
    sink. ``_clip_capture_turn_content`` tests the TOTAL, so the turn is a cut
    turn whose fresh marker reports the length actually seen.
    """
    from tortoise.sdk import (
        _CAPTURE_TRUNCATION_SENTINEL,
        _CAPTURE_TURN_CAP,
        _capture_turn_texts_with_redactions,
        _capture_turn_window,
    )
    content = ("A" * 100 + " …[truncated: original length "
               + "9" * 100_000 + " chars]")
    assert len(content) > _CAPTURE_TURN_CAP * 10
    windowed = _capture_turn_window([{"role": "user", "content": content}])
    body = windowed[0]["content"]
    assert len(body) <= _CAPTURE_TURN_CAP, len(body)
    assert _CAPTURE_TRUNCATION_SENTINEL in body
    assert f"original length {len(content)} chars]" in body, (
        "the fresh marker must report the total actually seen")
    # The stored-text sink (redaction-only over the window) preserves the bound.
    texts, _counts = _capture_turn_texts_with_redactions(windowed)
    assert len(texts[0][len("[user] "):]) <= _CAPTURE_TURN_CAP


def test_rfind_not_find_so_an_earlier_lookalike_cannot_hide_the_marker():
    """#4897 round-3 P3/M10: ``rfind`` is load-bearing, and was untested.

    ``_split_truncation_marker`` must find the marker THIS module appended — the
    LAST sentinel in the text. If it used ``content.find`` it would take an
    EARLIER sentinel-lookalike as the split point; the tail would then no longer
    ``fullmatch`` a marker, the split would return the whole content UNSPLIT,
    and the real trailing marker would enter the scan, where ``private_key``'s
    fail-closed ``\\Z`` branch eats it. The cut turn is stored UNMARKED — the
    round-2 P2 returns. The lookalike is ordinary user prose, so this is a body
    any client can send.
    """
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL as S
    # Inside the cap, so the round-3 pre-scan clip is NOT the behaviour under
    # test — only which sentinel the split picks.
    content = (
        "user pasted earlier: " + S + " original length 1 chars] "
        + "x" * 200 + " " + _pem("RSA PRIVATE KEY") + "\n"
        + "MIIEowIBAAKCAQEA" * 40 + " "
        + S + " original length 1234 chars]")
    assert len(content) <= 5000, "keep the clip out of this fixture"
    out, _counts = _redact_turn_contents(
        [{"role": "user", "content": content}])
    stored = out[0]["content"]
    assert "original length 1234 chars]" in stored, (
        "an earlier sentinel-lookalike moved the split point: the real marker "
        "entered the scan and a fail-closed rule ate it")


def test_a_marker_lookalike_cannot_hide_a_credential_tail():
    """#4897 round-3 P3/M11: ``fullmatch`` is load-bearing, and was untested.

    ``_split_truncation_marker`` returns the ENTIRE tail from the sentinel to
    end-of-text as the marker. If recognition used ``search`` instead of
    ``fullmatch``, a marker-shaped PREFIX followed by a credential would be
    classified as a marker and re-attached VERBATIM — the tail is never scanned,
    so the credential is STORED. ``fullmatch`` means a tail with anything after
    the marker is not a marker at all, and the credential stays in the scanned
    body. Security-relevant: ``search`` leaks.
    """
    from tortoise.sdk import _CAPTURE_TRUNCATION_SENTINEL as S
    key = "AKIA" + "ABCDEFGHIJKLMNOP"          # aws_access_key_id, 20 chars
    content = "filler. " * 50 + S + " original length 5 chars] " + key
    assert len(content) <= 5000, "keep the clip out of this fixture"
    out, counts = _redact_turn_contents(
        [{"role": "user", "content": content}])
    assert key not in out[0]["content"], (
        "a credential AFTER a marker-shaped prefix was re-attached verbatim — "
        "the tail would then never be scanned")
    assert counts.get("aws_access_key_id") == 1, (
        "the credential under a marker lookalike must be COUNTED, not just "
        "absent by accident")


def test_the_source_sink_scans_a_bounded_window(sdk, monkeypatch):
    """The Source scrub is bounded, and a non-str content cannot dodge it.

    Both halves are the same defect seen from two directions: the Source
    transcript builder receives the RAW, client-controlled conversation, so an
    unbounded scan is seconds of CPU per capture (the hosted caller runs it off
    the event loop on ``_CAPTURE_EXECUTOR`` — the bound is window parity and
    cost, not loop protection, #4911); and a ``content`` that is not a str used
    to be skipped by the scrubber and then stringified by that same builder —
    the credential landed in ``Source.summary`` while the receipt said 0.

    ⛔ The assertion on the non-str turn is the marker's PRESENCE, not merely the
    secret's ABSENCE. Absence alone is satisfied VACUOUSLY by any arrangement in
    which the turn never reaches the summary, and it therefore did not bind the
    control: neutralising ``redact_secrets`` left this test GREEN. The non-str
    turn is placed FIRST, so its marked credential is what the Source's derived
    vocabulary carries — which makes the marker check load-bearing. (Since
    #10000 the derivation is a CAPPED TOPIC lexicon, so the marker's words are
    only a *candidate* for the six that survive; the marker is therefore read on
    the scrubber's own output below, which is the property, and the coerced
    turn's presence on the node is pinned separately.)
    """
    _keyless(monkeypatch)
    # #4897 round 6: capture every string the scrubber is handed on the Source
    # path so the WINDOW itself is asserted, not just the absence of one value.
    # Row (b)'s absence assertion is vacuous on its own: dropping
    # ``_capture_turn_window`` from ``_materialize_session_source`` still scans
    # the whole raw turn (``len(raw)`` below) and still redacts ``beyond``, so
    # the test stayed GREEN under that mutation (measured). The scan-length
    # bound is what binds the control.
    from tortoise import sdk as sdk_mod
    from tortoise.sdk import _CAPTURE_TURN_CAP

    scanned: list[int] = []
    scanned_text: list[str] = []
    _real_redact = sdk_mod.redact_secrets

    def _spy(text: str):
        scanned.append(len(text))
        marked = _real_redact(text)
        # `redact_secrets` returns ``(text, counts)``; the text is what the
        # capture path goes on to derive the Source from.
        scanned_text.append(marked[0] if isinstance(marked, tuple) else marked)
        return marked

    monkeypatch.setattr(sdk_mod, "redact_secrets", _spy)
    secret = "sk_live_" + _fill(24)
    beyond = "sk-proj-" + _fill(64)
    sid = "sess-4911-source-bound"
    # A turn far larger than the stored window (its credential sits past the
    # 5,000-char cap), plus a structurally odd first turn carrying the secret.
    # The size is bound to a NAME so the prose and the failure message below can
    # reference it instead of a hand-copied number that drifts (round 6).
    raw = "pad " * 200_000 + beyond
    sdk._capture_session(
        [{"role": "user", "content": {"note": f"my key is {secret}"}},
         {"role": "user", "content": raw}],
        session_id=sid)

    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.summary, s.topics",
        params={"u": f"session:{sid}"}).result_set
    assert rows
    blob = (rows[0][0] or "") + " " + " ".join(rows[0][1] or [])
    # (a) the non-str turn's credential was COERCED, SCANNED and MARKED. This is
    #     the assertion that binds: with the scrubber neutralised the raw value
    #     is here instead of the marker and this reds.
    #
    #     ⛔ THE MARKER IS ASSERTED ON THE SCRUBBER'S OWN OUTPUT, not on the
    #     node's 6-word lexicon. Since #10000 the Source carries a CAPPED topic
    #     lexicon whose ties are broken alphabetically (#10852 P1: the old
    #     first-encountered tie-break made the lexicon a re-wording of the
    #     utterance in transcript order), so which six words survive is a
    #     function of the fixture's unrelated vocabulary — reading the marker
    #     there pins the SORT ORDER, not the redaction. The scrub's output is
    #     the property, and it is the one the neutralised-scrubber mutation
    #     reds.
    assert any("[REDACTED:stripe_secret_key]" in t for t in scanned_text), (
        "the credential was dropped rather than MARKED by the scrubber — "
        f"scanned windows carried no marker: {scanned_text!r}")
    assert "note" in blob, (
        "the non-str turn never reached the Source's derivation — its coerced "
        f"text is the only source of this word: {blob!r}")
    assert secret not in blob, (
        "a credential reached the session :Source — check the coercion path "
        "and the per-turn ordering")
    # (b) the turn beyond the 5,000-char cap was never persisted, so its
    #     credential cannot reach this sink (the documented residual is a
    #     PREFIX of a value cut mid-body in the stored TURN, not this sink).
    assert beyond not in blob, blob
    # (c) the WINDOW is load-bearing: every string the Source path scans is
    #     bounded by the cap. Without this assertion the mutation named above is
    #     invisible — and the sink is cheap *here* only because the cap holds.
    assert scanned, "the capture path never reached redact_secrets"
    assert max(scanned) <= _CAPTURE_TURN_CAP, (
        "the Source sink scanned an UNBOUNDED window — max scanned "
        f"{max(scanned)} chars vs the {_CAPTURE_TURN_CAP}-char cap; the "
        f"{len(raw)}-char raw turn should have been windowed before the scan")


# ── AC3: count recorded per session AND surfaced ───────────────────────────

def test_redaction_count_is_recorded_per_session_and_surfaced(sdk, monkeypatch):
    """The count is on the Session node and on the receipt, with a warning."""
    _keyless(monkeypatch)
    sid = "sess-4911-count"
    conv = [
        {"role": "user", "content": "two here: sk_live_" + _fill(24)
         + " and whsec_" + _fill(24)},
        {"role": "assistant", "content": "nothing sensitive in this one"},
    ]
    res = sdk._capture_session(conv, session_id=sid)

    assert res["capture_redactions"] == 2
    assert any("redacted" in w for w in res["warnings"]), res["warnings"]
    assert _session_redactions(sdk, sid) == 2

    clean_sid = "sess-4911-clean"
    clean = sdk._capture_session(
        [{"role": "user", "content": "a session with no credentials in it"}],
        session_id=clean_sid)
    assert clean["capture_redactions"] == 0
    assert not any("redacted" in w for w in clean["warnings"])
    assert _session_redactions(sdk, clean_sid) == 0


def test_capture_redactions_survives_a_journal_only_replay(tmp_path, monkeypatch):
    """The Session property has a journal carrier, so a rebuild restores it.

    The live write is a raw ``SET`` inside ``_write_capture_turns``; without a
    trailing ``SessionRecorded`` a journal-only rebuild restored the field null
    — the same live/replay divergence #3664/#3722 removed for ``capture_ok``.
    Exercised through the apply()-based engine (wipe + ``recover_from_log``),
    the pattern ``tests/test_capture_entity_attachment_3664.py`` established.
    """
    _keyless(monkeypatch)
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(str(tmp_path / "g.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        sid = "sess-4911-journal"
        sdk._capture_session(
            [{"role": "user", "content": "key sk_live_" + _fill(24)}],
            session_id=sid)
        proj = sdk._get_proj()
        assert _session_redactions(sdk, sid) == 1

        proj.g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
        from tortoise.consistency import recover_from_log
        result = recover_from_log(str(events), proj)
        assert result["recovered"] is True, result
        assert _session_redactions(sdk, sid) == 1
    finally:
        sdk.close()


# ── AC4: one control site, at the shared stored-text definition ────────────

def _functions_calling(path: Path, name: str) -> set[str]:
    """Enclosing function names of every call to ``name`` in ``path``."""
    tree = ast.parse(path.read_text())
    owners: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for sub in ast.walk(node):
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                    and sub.func.id == name):
                owners.add(node.name)
    return owners


def _redact_call_owners(path: Path) -> set[str]:
    """Names of the functions that call `redact_secrets` in `path`.

    Attributed per enclosing `def`, so a DUPLICATE control introduced in a new
    function shows up as an unexpected owner rather than being counted as the
    same site.
    """
    return _functions_calling(path, "redact_secrets")


def test_control_lives_at_the_single_stored_text_chokepoint():
    """ONE function applies the scrubber; every capture consumer routes to it.

    ``_redact_turn_contents`` is where the scrubber is applied on the capture
    paths, and the consumers that must be covered are enumerated by
    name — so adding a persisting sink without routing it through the control
    reds here, and duplicating the control reds here too. ``_capture_turn_texts``
    (the shared stored-text definition, and what the #4675 client-side
    confirmation compares against) delegates to it.
    """
    assert _redact_call_owners(_REPO / "tortoise" / "sdk.py") == {
        # TWO adapters, and deliberately no third: ``_redact_turn_contents``
        # scrubs a conversation (the capture path's input shape) and
        # ``_redact_summary_strings`` scrubs an arbitrary payload (the v1
        # caller-supplied ``summary=``, which never passes through a
        # conversation). A new sink that calls the scrubber itself reds here.
        "_redact_turn_contents", "_redact_summary_strings"}
    assert _redact_call_owners(_REPO / "tortoise" / "hosted_api.py") == set(), (
        "the hosted lane must get the control through sdk (the capture helpers "
        "and the extractor), not by calling the scrubber itself")
    consumers = _functions_calling(_REPO / "tortoise" / "sdk.py",
                                  "_redact_turn_contents")
    assert consumers == {
        "_capture_turn_texts_with_redactions",   # the stored turn text
        "_materialize_session_source",           # the session :Source sink
        "_extract_session_llm",                  # the M2 extraction leg
        "_extract_session_v2",                   # the v2 extraction leg
        "_commit_session_v2",                    # the public commit sibling
        "_commit_session_v1",                    # ... and its v1 sibling
    }, consumers

    secret = "sk-proj-" + _fill(64)
    assert secret not in _capture_turn_texts(
        [{"role": "user", "content": secret}])[0]


# ── The local-spool decision, pinned ───────────────────────────────────────

def test_local_spool_keeps_the_raw_turn_by_decision(tmp_path):
    """DECISION (recorded on #4911): the LOCAL raw spool is OUT of scope.

    ``capture_spool`` is the user's own write-ahead log on the user's own
    machine, and its INPUT is the harness's session transcript
    (``~/.pi/agent/sessions/…/*.jsonl``, ``~/.claude/projects/…/*.jsonl``),
    which we do not own and which retains the bytes verbatim. Redacting only
    our copy would be a fidelity loss with no security gain, and it would place
    a cross-trust-domain control inside the domain it does not protect — while
    the acceptance criterion asks for the control at the SINGLE turn-write
    chokepoint. The boundary that matters is local -> hosted multi-tenant, and
    that is where the redaction sits.

    This test fails if the spool is redacted, on purpose: that is a scope
    change, and it must move with the decision recorded on the issue and in the
    PR body, not silently.
    """
    secret = "ghp_" + _fill(36)
    root = tmp_path / "spool"
    capture_spool.write_spool_entry(
        root,
        capture_spool.Snapshot(
            session_id="sess-4911-spool",
            turns=[{"role": "user", "content": f"token {secret}"}],
            source="test",
            machine_id="m1",
        ))
    stored_turns = capture_spool.read_spool_turns(root, "sess-4911-spool")
    blob = "\n".join(t.get("content", "") for t in stored_turns)
    assert secret in blob, (
        "the local spool was redacted — that reverses the recorded decision "
        "that the local raw store is out of scope for #4911; update the "
        "decision on the issue and in the PR body first")
    assert _redact_call_owners(_REPO / "tortoise" / "capture_spool.py") == set()


def test_unterminated_and_partial_shapes_do_not_fail_open():
    """The shapes a matcher that only knows well-formed input gets wrong.

    * A PEM header whose ``-----END …-----`` line was DELETED (one editor
      keystroke) must not store the key body verbatim — otherwise the whole
      rule is bypassable by the person pasting the key.
    * A PEM block whose END falls past the per-turn 5,000-char cut is the same
      case arriving through the cap.
    * The label grammar is wider than ``[A-Z ]``: the ssh.com/Tectia and DH
      headers are real private keys too.
    * Slack's app-level (``xapp-``) and config (``xoxe``) tokens are in the
      same credential class as ``xoxb-``.
    """
    body = "MIIEowIBAAKCAQEA" + _fill(200)
    unterminated = _pem("RSA PRIVATE KEY") + f"\n{body}"
    out, counts = redact_secrets(unterminated)
    assert body not in out, "an END-less PEM header stored the key body"
    assert counts.get("private_key") == 1

    # Truncated by the turn cap: the END line never reaches the scrubber.
    long_block = (_pem("OPENSSH PRIVATE KEY") + "\n" + _fill(6000)
                  + "\n" + _pem_end("OPENSSH PRIVATE KEY"))
    out2, counts2 = redact_secrets(long_block[:5000])
    assert counts2.get("private_key") == 1, "a cap-truncated PEM block escaped"
    # The whole header+body span is REPLACED (not merely prefixed): the marker
    # is the entire output, so none of the 5,000 stored characters survive.
    assert out2 == "[REDACTED:private_key]", out2[:80]

    for value in ("xapp-1-A0123456789-9876543210987-" + _fill(40),
                  "xoxe.xoxp-1-" + _fill(60)):
        out3, counts3 = redact_secrets(f"token {value}")
        assert value not in out3, value[:8]
        assert counts3.get("slack_token") == 1

    # Label families outside `[A-Z ]` — both are real PEM private keys.
    for label in ("SSH2 ENCRYPTED PRIVATE KEY", "X9.42 DH PRIVATE KEY"):
        out4, counts4 = redact_secrets(
            f"{_pem(label)}\n{body}\n{_pem_end(label)}")
        assert body not in out4, label
        assert counts4.get("private_key") == 1, label

    # A dangling header followed by ORDINARY text must not leak: the
    # fail-closed branch redacts from the header onward (over-redaction is the
    # safe direction), which is why it cannot be dropped from the rule.
    out5, counts5 = redact_secrets(f"key {_pem('EC PRIVATE KEY')}\n{body}")
    assert body not in out5
    assert counts5.get("private_key") == 1


def test_a_credential_touching_a_word_character_is_still_redacted():
    """The boundary is ``(?![A-Za-z0-9])``, not ``\b`` — ``_`` is a word char.

    Two distinct failures wore the same ``\b``: (a) a real token sitting
    against an underscore did not match at all, and (b) a greedy body could
    BACKTRACK to an internal ``-`` and replace only the token's prefix —
    leaving the secret body in cleartext while the count said it was redacted.
    Both are false assurances from a control whose whole job is to be trusted.
    """
    for case, kind, value in CASES:
        out, counts = redact_secrets(f"key {value}_suffix")
        assert value not in out, (
            f"{case}: still stored against an underscore — a word-boundary "
            "terminator let a greedy body backtrack to an internal `-`")
        assert counts.get(kind), f"{case}: not counted"

        # #4911 cycle 2: the boundary must hold on the LEADING side too. `_`
        # and `-` are body characters, so a real token can be glued straight
        # after one. Narrowing the lookbehind to exclude them was tried to buy
        # scan speed and silently stopped matching these — a LEAK, not a
        # tightening (measured `pre='_' -> {}` where the old rule gave
        # `{'jwt': 1}`). Pin both directions so the trade cannot be re-made.
        for pre in ("_", "-"):
            lead_out, lead_counts = redact_secrets(f"key {pre}{value}")
            assert value not in lead_out, (
                f"{case}: still stored after a leading {pre!r} — the "
                "lookbehind was narrowed past a real body character")
            assert lead_counts.get(kind), f"{case}: not counted after {pre!r}"

    # Context-anchored form: the JSON/YAML shape a pasted config actually has,
    # where the key's closing quote sits between the name and the separator.
    secret = _synth("wJalrXUtnFEMI", "/K7MDENG", "/bPxRfiCYEXAMPLEKEY")
    for text in (f'{{"aws_secret_access_key":"{secret}"}}',
                 f'aws_secret_access_key: "{secret}"',
                 f'{{"AWS_SECRET_ACCESS_KEY":"{secret}"}}'):
        out, counts = redact_secrets(text)
        assert secret not in out, text
        assert counts.get("aws_secret_access_key") == 1, text
        assert "aws_secret_access_key" in out.lower(), (
            "the anchor name is kept so the record stays diagnostic")

    # The exact backtracking case: the token continues past an internal `-`.
    slack_body = _fill(16)
    slack = _synth("xox", "b-", _fill(12), "-", slack_body, "_suffix")
    out, counts = redact_secrets(f"token {slack}")
    assert slack_body not in out, out
    assert counts == {"slack_token": 1}


# ── The false positives the issue recorded, and idempotency ────────────────

def test_anchored_shapes_do_not_redact_prose():
    """The measured #4911 false-positive class stays untouched.

    A naive ``CONTAINS 'sk-'`` census over production returned 193 nodes and
    every one was prose: ``risk-``, ``disk-``, ``task-`` all contain ``sk-``.
    The token-start anchor is what separates a shape match from a substring
    match; a regression to an un-anchored ``sk-[A-Za-z0-9_-]{16,}`` reds here.
    """
    prose = [
        "The risk-assessment of the disk-utilisation-report is on the "
        "task-list-of-long-items, and the disk-usage metrics look fine.",
        "A risk-free task-oriented disk-backed pipeline.",
        "AKIA and AIza are prefixes; so are ghp_, xoxb- and jv_live_.",
        # The TypeSafe prefix is not a shape on its own: `apikey_` with no hex pair
        # after it, and a short pair, both stay prose.
        "Set apikey_ in the console, then copy the key id and secret.",
        "The apikey_a1b2 field is the id, not a credential.",
        # …and a SHORT PAIR stays prose too. This row pins the ANCHOR (a body that
        # is not hex never reaches the rule); the FLOORS are pinned by
        # `test_the_typesafe_rule_is_pinned_at_its_measured_shape`, which is what
        # reds a `{1,}` rule — this row alone does not.
        "The apikey_ids_secret pair is configured in the console.",
        # An uppercase heading is not a credential. Note WHY: the 24-hex floor, not
        # the prefix's case — the prefix is case-insensitive, so that a future
        # uppercase mint cannot leak whole (pinned in the measured-shape test).
        "APIKEY_THE_FIELD_NAMES_THE_KEY is the heading in the console.",
        # The legacy host's body floor is 8: a shorter suffix is an id, not a key.
        "The jv_live_abc field in the old console was the id.",
        "the bearer of bad news in a long-standing dispute",
        # Measured false positive of an earlier revision: at a 20-char body
        # floor the generic `sk-` rule matched this scikit-learn abbreviation.
        "Run the sk-learn-pipeline-version-2 experiment after the rerun.",
        # The URL-SHAPE fixture table stays spared, and the reason is the
        # MODULE, not a list: every entry is missing a host (`https://user:pass@`)
        # or a password (`https://:443`, `https://@`), so none is a
        # password-bearing URL. This is the 9-match half of the original
        # measurement.
        "'https://@','https://:443','https://host?','https://user:pass@'",
        # ⛔ REMOVED FROM THIS LIST BY #5326, ON PURPOSE — these two ARE
        # password-bearing connection URLs and are now redacted:
        #   docker://:falkordb@localhost:6379/tortoise_test_matrix
        #     (the 167-match half of the original measurement: a real password
        #      field holding the FalkorDB image's public default, which used to
        #      be in this list because the OLD rule's class was "any URL with an
        #      `@`" — it required no password and anchored no scheme)
        #   postgres://admin:s3cr3tpassword@db.internal:5432/prod
        #     (pinned as a DECISION by #4911, deliberately reversed here)
        # Both are pinned as POSITIVE cases, with the measured cost and the
        # rejected alternative, in tests/test_connection_url_redaction_5326.py.
    ]
    for text in prose:
        assert redact_secrets(text) == (text, {}), text
    for bare in ("AKIA", "AIza", "ghp_", "xoxb-", "eyJhbGci"):
        assert redact_secrets(bare) == (bare, {})


def test_the_typesafe_rule_is_pinned_at_its_measured_shape():
    """Every way the rule can silently stop covering the real key.

    The shape is MEASURED (console-minted key, 2026-10-26): 36 hex, a separator,
    64 hex, lowercase. Five things must hold, and each one had a way to fail:

    (a) a value followed by a WORD character still redacts WHOLE. This leg pins the
        ALNUM lookahead mutant — cast to `(?![A-Za-z0-9])` the match backs off to the
        segment-1-only alternative, so the second segment survives in cleartext while
        the count still reads 1 (measured in review). The shipped hex lookahead is
        INERT by construction (body class == lookahead class, greedy), so DELETING it
        is behaviourally equivalent and no assertion here distinguishes that — see
        the rule's comment, which says the same;
    (b) the first-segment floor is a floor and there is NO ceiling — a decoy
        `{1,}` reds the `apikey_a1b2` prose row; the prose rows are spared by run
        LENGTH and by the `_`/space that stops them (3-4 characters against a floor
        of 24), so the hex-NESS of the class is pinned separately, by a 40-character
        non-hex word the alnum widening would eat (and, past the separator, a second
        one for the TAIL class); a FIRST-segment ceiling
        (`{24,48}`) matches nothing on a longer body and leaks it WHOLE, while a
        SECOND-segment ceiling leaks the tail;
    (c) prefix AND body are case-INSENSITIVE — a future uppercase mint must not
        leak (an earlier case-sensitive prefix let `APIKEY_<36>_<64>` through with
        the count at 0), while prose starting with the literal stays prose: the
        sparing is run length against the 24-hex floor plus a non-body character
        (`_`, space) ending the run, NOT case. Both halves are asserted, the prose
        one included;
    (d) `\s*` sits at BOTH wrap positions — around the `_` and after the prefix —
        for literal whitespace. An ESCAPED `\n` is a different residual and the
        POSITION decides its severity, so both are asserted in (e): at the separator
        segment 1 is still caught (count 1, tail survives), at the PREFIX the anchor
        literal is defeated and nothing matches at all (count 0, whole key survives). The prefix-adjacent one is the dangerous one: a break there defeats
        the anchor literal, and without it the whole key came back byte-identical
        with the count at 0 (measured). The tail FLOOR (8) catches a TRUNCATED key
        (`apikey_<36 hex>_<16 hex>…`, what a compaction summary or a display
        ellipsis leaves — present in the measured corpus), and the second segment
        being OPTIONAL is what catches the TAIL-ABSENT form (`apikey_<36 hex>`,
        cut AT the separator) — two different cases, pinned separately;
    (e) the SPLIT shapes are recorded here rather than narrated in the rule's
        comment, so the record cannot drift from the behaviour — INCLUDING the
        mid-segment ones, which are deliberately NOT tolerated (whitespace inside
        the body would let a match cross into following text that starts with a
        hex character; measured on the linearity family), so they are pinned as
        residuals rather than described.
    """
    key = _synth("apikey_", "a1b2c3d4e5f6a7b8" * 2, "c1d2", "_",
                 "e5f6a7b8c9d0e1f2" * 4)
    first, second = key.split("_")[1], key.split("_")[2]
    assert (len(first), len(second)) == (36, 64), (len(first), len(second))

    # (a) glued to a word character on the trailing side. The `second not in out`
    # leg is the one that matters: with an ALNUM lookahead the match backtracks to
    # the segment-1-only alternative, so the second segment survives in cleartext
    # while the count reads 1 — a green-looking redaction that is not one.
    for suffix in ("Z", "Zebra", "0"):
        out, counts = redact_secrets(f"key {key}{suffix}")
        assert key not in out, (
            f"a trailing {suffix!r} un-redacted the whole key — the lookahead is "
            "not the body class minus its own characters")
        assert second not in out, (
            f"a trailing {suffix!r} left the SECOND SEGMENT in cleartext — the "
            "lookahead is not the body class minus its own characters")
        assert counts.get("typesafe_api_key") == 1, suffix

    # (b) the first-segment floor is a FLOOR (23 prose, 24 redacts) and there is no
    # ceiling anywhere: the measured shape is 36/64, so a 60-hex first segment and
    # a 100-hex second segment are still OURS to redact — a bounded class
    # (`{24,48}/{48,96}`) matches NOTHING on them (a greedy body with no shorter
    # alternative), so the whole credential survives. The tail is optional and
    # floors at 8, so a TRUNCATED key is caught too.
    hexes = "a1b2c3d4e5f6a7b8" * 8
    # …and NO upper bound: both rows below are above the measured shape, and a
    # bounded class (`{24,48}/{48,96}`) matches NOTHING on them — a greedy body
    # followed by another hex char has no shorter alternative, so the whole
    # credential survives (the `st_` `{32}` failure mode, measured in review).
    # `(36, 8)` sits ON the tail floor: without it a narrowing to `{9,}`-`{16,}`
    # ran green while an 8-11 hex tail survived in cleartext with the count still
    # 1. `(100, 64)` and `(36, 100)` keep the "no ceiling" claim honest on BOTH
    # segments (a `{24,64}` first segment would otherwise pass).
    for seg1, seg2, redacts in ((23, 64, False), (24, 64, True),
                                (36, 8, True), (36, 16, True), (36, 47, True),
                                (60, 64, True), (100, 64, True), (36, 100, True)):
        cand = "apikey_" + hexes[:seg1] + "_" + hexes[:seg2]
        out, counts = redact_secrets(f"key {cand}")
        assert (cand not in out) is redacts, (
            f"{seg1}/{seg2} hex: expected redacted={redacts} — the floor on the "
            "segment lengths moved")
        if redacts:
            # ⛔ `cand not in out` is satisfied by redacting ANY part, so a tail
            # floor of {16,}/{24,}/{47,} all passed while the second segment
            # survived in cleartext with the count still 1 — the "record looks
            # redacted" failure. Pin the SEGMENT, not the string.
            assert hexes[:seg2] not in out, (
                f"{seg1}/{seg2} hex: the SECOND SEGMENT survived in cleartext")

    # …and the TAIL-ABSENT form: optionality is what catches `apikey_<36 hex>` with
    # no separator at all, and it is pinned HERE because a required tail redacts
    # every row above identically (a 16-hex tail is already above the floor). Its
    # only other exercise is the linearity family, whose subject is speed.
    bare_out, bare_counts = redact_secrets(f"key apikey_{first}")
    assert first not in bare_out, (
        "a tail-less key (`apikey_<36 hex>`, cut at the separator) survived — the "
        "second segment is no longer optional")
    assert bare_counts.get("typesafe_api_key") == 1, bare_counts

    # (b, cont.) the hex-NESS of the body class, which the prose rows above do NOT
    # pin: `APIKEY_THE_FIELD…` and `apikey_a1b2` are spared by their run LENGTH (3-4
    # characters against a floor of 24) and by the `_`/space that stops them, so a
    # body widened to `[A-Za-z0-9]{24,}` kept every prose row green (measured). A
    # 40-character non-hex word after the prefix is what that widening eats.
    word = "g" * 40
    word_out, word_counts = redact_secrets(f"key apikey_{word}")
    assert word_out == f"key apikey_{word}" and word_counts == {}, (
        "a 40-character NON-HEX run after the prefix was redacted — the body class "
        "is not hex-only")
    # …and the same for the TAIL class, which the row above cannot constrain: it has
    # no separator, so widened to `[A-Za-z0-9]{8,}` the tail ate this run and the
    # whole suite stayed green. Here segment 1 IS redacted and the tail must not be.
    tail_word_out, tail_word_counts = redact_secrets(f"key apikey_{first}_{word}")
    assert word in tail_word_out, (
        "a 40-character NON-HEX run after the separator was redacted — the TAIL "
        "class is not hex-only")
    assert tail_word_counts == {"typesafe_api_key": 1}, tail_word_counts

    # (c) prefix case-sensitivity, body case-insensitivity — the PREFIX is the
    # vendor's lowercase literal, the HEX is a mint we do not control
    upper_key = "apikey_" + (first + "_" + second).upper()
    out, counts = redact_secrets(f"key {upper_key}")
    assert upper_key not in out, "an UPPERCASE mint leaked"
    # ⛔ `upper_key not in out` is satisfied by redacting SEGMENT 1 ALONE, so on its
    # own it does not pin the TAIL's hex class: with the tail narrowed to
    # `[0-9a-f]` the whole suite stayed green (78 passed) while
    # `apikey_<UPPER36>_<UPPER64>` came out as `[REDACTED:typesafe_api_key]_E5F6…`
    # with the count still 1 — the "record looks redacted" leak, in the leg whose
    # docstring says "a future uppercase mint must not leak". Pin the SEGMENT.
    assert second.upper() not in out, (
        "the SECOND SEGMENT of an uppercase mint survived — the tail's hex class "
        "is not case-insensitive")
    assert counts.get("typesafe_api_key") == 1
    heading = "APIKEY_" + (first + "_" + second).upper()
    heading_out, heading_counts = redact_secrets(f"key {heading}")
    assert heading not in heading_out, (
        "an UPPERCASE-PREFIX mint leaked whole — the prefix must be "
        "case-insensitive, like the body")
    assert second.upper() not in heading_out, (
        "the SECOND SEGMENT of an uppercase-PREFIX mint survived — the prefix "
        "matched and the tail did not")
    assert heading_counts.get("typesafe_api_key") == 1, heading_counts
    # …and the NEGATIVE half of (c), pinned rather than probed by hand: widening the
    # prefix to BOTH cases must not eat prose that merely starts with the literal.
    for prose in ("APIKEY_THE_FIELD_NAMES_THE_KEY is the heading",
                  "The apikey_a1b2 field is the id",
                  "Set apikey_ in the console"):
        assert redact_secrets(prose) == (prose, {}), prose

    # (d) wrapped at the separator (terminal width), as `jwt` is
    for wrapped in (f"key apikey_{first}\n_{second}",
                    f"key apikey_{first} _ {second}"):
        out, counts = redact_secrets(wrapped)
        assert first not in out and second not in out, (
            "a wrapped key left half of it in cleartext")
        assert counts.get("typesafe_api_key") == 1, wrapped
    # …and wrapped right AFTER the prefix, which is the shape that defeated the
    # anchor literal itself: with no `\s*` at that position the key came back
    # byte-identical and the count read 0 — total cleartext that looks like a clean
    # scan. Both separators.
    for wrapped in (f"key apikey_\n{first}_{second}",
                    f"key apikey_ {first}_{second}"):
        out, counts = redact_secrets(wrapped)
        assert first not in out and second not in out, (
            "a prefix-adjacent wrap left the key in cleartext")
        assert counts.get("typesafe_api_key") == 1, wrapped
    # …and the BREADTH of both `\s*` runs, not just the single-character case: an
    # indented wrap is the common one, and narrowing either `\s*` to `\s{0,1}`
    # (or `[ \n]`) passed every leg above while `apikey_\n    <36 hex>` matched
    # nothing and returned the key whole. Pins the class too: CR, LF, tab, spaces.
    wide = redact_secrets(f"key apikey_\r\n\t  {first} \t _ \r\n  {second}")
    assert first not in wide[0] and second not in wide[0], (
        "a MULTI-character / tab / CR wrap left part of the key in cleartext")
    assert wide[1].get("typesafe_api_key") == 1, wide

    # (e) a MID-SEGMENT split — the residual the rule's comment points here for,
    # so the record is the assertion rather than a narrative that re-stales:
    #   · below the floor (12 hex before the break) nothing matches, both halves live
    #   · at/above it (30 hex) the pre-break run IS redacted, the rest survives
    #   · in the second segment the leading part is redacted, the tail survives
    low = redact_secrets(f"key apikey_{first[:12]}\n{first[12:]}_{second}")
    assert low[1] == {}, "a split below the floor should not match at all"
    # …and the WORST mid-segment shape, one hex short of the floor (23): nothing
    # matches, so the WHOLE key survives with the count at 0 — total cleartext that
    # reads as a clean scan. It is pinned as EXPECTED (see the rule's comment for why
    # whitespace in the body is declined), not left to be discovered.
    worst = redact_secrets(f"key apikey_{first[:23]}\n{first[23:]}_{second}")
    assert worst[1] == {}, "a split one hex short of the floor must not match"
    assert (first[:23] in worst[0] and first[23:] in worst[0]
            and second in worst[0]), (
        "the 23-hex split is the total-cleartext residual — if any part of it now "
        "redacts, the rule tolerates whitespace inside a hex segment and the "
        "comment is stale")
    high_out, high_counts = redact_secrets(
        f"key apikey_{first[:30]}\n{first[30:]}_{second}")
    assert high_counts.get("typesafe_api_key") == 1, (
        "a split at/above the floor must still redact the pre-break run")
    assert first[:30] not in high_out, high_out
    # …and pin the SURVIVOR too, not just the redacted run: the rest of segment 1
    # and ALL of segment 2 stay in cleartext, which is the extent of the residual
    # this shape is documented to leave (asserting only `first[:30] not in out` is
    # satisfied by redacting any part, and would stay green if the rule narrowed).
    assert first[30:] + "_" + second in high_out, high_out
    tail_out, tail_counts = redact_secrets(
        f"key apikey_{first}_{second[:47]}\n{second[47:]}")
    assert tail_counts.get("typesafe_api_key") == 1, (
        "a second-segment split must redact the leading part")
    assert second[:47] not in tail_out, tail_out
    # …and the SURVIVOR of that shape, by the doctrine stated for the 30-hex split
    # above: the rest of the tail is the residual this shape is documented to leave,
    # and a rule that widened to swallow it would keep the assertion green.
    assert second[47:] in tail_out, tail_out
    # …and BELOW the tail floor (6 hex before the break) the whole remaining tail
    # survives while the count still reads 1 — the widest surviving span of any
    # split shape, so it is asserted rather than described.
    sub8_out, sub8_counts = redact_secrets(
        f"key apikey_{first}_{second[:6]}\n{second[6:]}")
    assert sub8_counts.get("typesafe_api_key") == 1, (
        "the prefix must still be redacted below the tail floor")
    assert first not in sub8_out, sub8_out
    assert second[6:] in sub8_out, (
        "below the tail floor the remaining tail is EXPECTED to survive — if this "
        "row ever fails the rule got WIDER, so re-derive the residual")
    # …and the ESCAPED form: raw JSONL on disk holds a wrap as a literal backslash-n,
    # which `\s*` does not match, so the whole second segment survives with the
    # count reading 1. Out-of-repo exposure only — the in-repo capture path decodes
    # and `_normalize()`s before redacting — but the residual is recorded here.
    escaped_out, escaped_counts = redact_secrets(
        f"key apikey_{first}" + "\\n_" + second)
    assert escaped_counts.get("typesafe_api_key") == 1, escaped_counts
    assert first not in escaped_out, escaped_out
    assert second in escaped_out, (
        "the escaped-newline residual changed — if the second segment is now "
        "redacted too, the rule got WIDER and this row must be re-derived")
    # ⛔ …and the SAME escape at the PREFIX, which is the WORSE position: it defeats
    # the anchor literal, so NOTHING matches and the whole key survives with the
    # count at 0 — the total-cleartext case (d) warns about, one shape over from the
    # separator escape asserted above. Recorded as the residual it is.
    esc_pfx_out, esc_pfx_counts = redact_secrets(
        "key apikey_" + "\\n" + first + "_" + second)
    assert esc_pfx_counts == {}, (
        "the prefix-adjacent escaped wrap now redacts — re-derive this residual")
    assert first in esc_pfx_out and second in esc_pfx_out, esc_pfx_out


def test_the_window_bounds_the_text_before_the_scan():
    """The window bounds the RETURNED text, and the redactor only redacts.

    #4897 round 5 moved the cap to ``_capture_turn_window`` (the sole clipper,
    applied to RAW text) and made ``_redact_turn_contents`` redaction-only. The
    property that still matters is the one the old test protected: a credential
    past the window is never returned (the window cut it before the scan) and a
    credential inside the window is redacted and counted. A cap that does not
    cap is a leak, not a performance knob.
    """
    from tortoise.sdk import _capture_turn_window
    secret = "sk-proj-" + _fill(64)
    long_turn = "x" * 5500 + " " + secret + " tail"
    out, counts = _redact_turn_contents(
        _capture_turn_window([{"role": "user", "content": long_turn}]))
    assert len(out[0]["content"]) <= 5000, "the window did not bound the result"
    assert secret not in out[0]["content"]
    assert counts == {}
    # ... for EVERY input type, not just str: a non-str turn is coerced and cut
    # by the window too (a 100k-item list came back whole, with the credential
    # still in it, before the coercion was added).
    out, counts = _redact_turn_contents(
        _capture_turn_window(
            [{"role": "user", "content": ["z"] * 100_000 + [secret]}]))
    assert isinstance(out[0]["content"], str)
    assert len(out[0]["content"]) <= 5000
    assert secret not in out[0]["content"]
    # A turn that needs no cut is passed through untouched (same object).
    turn = {"role": "user", "content": 5}
    out, counts = _redact_turn_contents([turn])
    assert out[0] is turn and counts == {}
    # A match inside the window still redacts and still counts.
    out, counts = _redact_turn_contents(
        _capture_turn_window(
            [{"role": "user", "content": secret + "\n" + "x" * 6000}]))
    assert secret not in out[0]["content"]
    assert counts == {"openai_api_key": 1}


def test_a_caller_supplied_summary_is_scrubbed():
    """The v1 ``summary=`` argument never meets the conversation scrub.

    It is rendered into ``construct_graph``'s prompt AND POSTed to
    ``/v1/sessions/commit`` (whose writes have no scrubber), so the credential
    has the same route to the graph as a pasted one — pinned here, including
    that the caller's own object is not mutated and the shape is preserved.
    """
    secret = "glpat-" + _fill(24)
    caller = {"points": [{"content": f"token {secret}"}],
              "operators": ("plain",), "n": 3, "flag": True, "none": None}
    scrubbed = _redact_summary_strings(caller)
    assert secret not in str(scrubbed)
    assert "[REDACTED:gitlab_token]" in scrubbed["points"][0]["content"]
    assert scrubbed["n"] == 3 and scrubbed["flag"] is True
    assert scrubbed["none"] is None
    assert isinstance(scrubbed["operators"], tuple)
    assert secret in caller["points"][0]["content"], "caller object mutated"

    # KEYS are rendered into the prompt by json.dumps, so they are scrubbed too.
    keyed = _redact_summary_strings({"session": {"summary": "hi"},
                                     secret: "innocuous"})
    assert secret not in str(keyed)
    assert "[REDACTED:gitlab_token]" in list(keyed)

    # A cyclic or very deep summary MUST NOT turn into an unhandled
    # RecursionError: before this delta such a payload reached construct_graph,
    # whose json.dumps ValueError was swallowed. A public method may not crash.
    cyclic: dict = {"a": 1}
    cyclic["self"] = cyclic
    assert isinstance(_redact_summary_strings(cyclic), dict)
    deep: dict = {"a": 1}
    for _ in range(200):
        deep = {"a": deep}
    assert isinstance(_redact_summary_strings(deep), dict)


def test_every_rule_scans_linearly_on_adversarial_input():
    """No rule may re-scan the tail from every candidate start (T7, #5296).

    ``test_the_jwt_rule_scans_linearly_on_adversarial_input`` was the original
    name; it is generalised because TWO rules shipped superlinear the same way
    and only one of them was covered (#4911 cycles 1 and 2). Each family is a
    run whose candidate cannot complete its required delimiter:

      * ``("eyJ" + "A"*10) * n`` — the shipped input. Every ``eyJ`` after the
        first is preceded by ``A``, so the lookbehind rejects it before any body
        work: it CANNOT discriminate, which is why the historical test passed
        with the guard reverted.
      * ``("_eyJ" + "A"*50 + "_") * n`` — the ``jwt`` first segment is what
        made this quadratic: unbounded, every candidate consumed the whole run
        (0.85 s @55k → 2.83 s @110k → 10.50 s @220k). Bounding that segment at
        512 characters — NOT narrowing the lookbehind, which dropped recall —
        makes it linear.
      * ``"-----BEGIN " * n`` — the ``private_key`` label class in front of a
        REQUIRED ``PRIVATE KEY-----`` suffix: unbounded it consumed the tail and
        backtracked for the suffix at every start (0.018 s @11k → 1.276 s @44k
        → 5.752 s @88k). Bounded at 40 characters it is linear.
      * ``connection_url`` (#5326) — four families, because that rule has
        THREE class runs in front of required delimiters rather than one, and
        its password class is the table's only LAZY one: a candidate whose
        userinfo never closes (``postgres://`` + a long run, no ``:``), one
        whose password run is all ``@`` (the lazy expansion and the host retry),
        one whose host run is long with no ``@`` (the host class backtracks for
        the boundary), and a dense ``://`` run with no scheme at all. Its first
        three sizes are smaller because the families are far denser per
        character than the other two (the ``@`` family is ~1 s/MB).
      * ``typesafe_api_key`` — two families, because that rule is two greedy
        quantifiers PLUS an optional group carrying its own whitespace class. One stops
        one hex short of the body floor (never reaches the quantifier minimum);
        the other satisfies the body and offers a tail UNDER its floor, so the
        optional branch is entered and fails — the path a nested quantifier
        blows up on. Each family carries a ``spared`` flag: the second one
        legitimately redacts segment 1, so it asserts one marker per unit and
        the under-floor tail left intact, instead of "nothing was redacted".

    Scaling, not just a wall-clock threshold: a generous absolute bound alone
    cannot certify linearity (and did not — the reverted `jwt` rule passed the
    shipped 5.0 s bound). 2x input may not cost more than 3x time.

    CPU TIME, not wall, is the asserted quantity (#9474's own recommendation —
    "measure CPU time / call count instead of wall clock"). A shared runner
    inflates WALL without touching the scan, and this leg was measured red on
    exactly that: on a saturated arm64 CI leg it reported ``0.508s for 200 units
    → 1.538s for 2x input`` — **3.03x against the 3.0x bound**, i.e. a 1%
    overrun decided by one preemption inside one sample, which is a load
    measurement and not a superlinear rule (#9431's class). CPU time is what a
    re-scanning rule actually spends (4x input cost 70x time in the measurements
    recorded above), and it does not move when the box is busy. WALL is still
    measured and REPORTED in the failure message — never asserted — so a slow
    host stays visible instead of silent.

    A single pair of samples still decides nothing: if the first pair trips the
    bound, the pair is measured AGAIN and the leg fails only when the second pair
    agrees. A real re-scanning rule is 4x-70x here, so it trips both pairs; a
    contention event does not survive a second measurement.
    """
    import time

    #: 2x input may not cost more than this multiple of the CPU time.
    _SCALING_BOUND = 3.0

    #: ``(name, build, units, spared)`` — per-family unit count, because the
    #: families differ by up to ~700x in characters per unit (see the docstring).
    #: ``spared`` = the run holds no complete credential, so nothing may be
    #: redacted and the text must come back byte-identical (keeping the timing
    #: about the SCAN, not about replacement work). The one non-spared family
    #: exists because the alternation that matters cannot be reached otherwise.
    families = (
        ("shipped eyJ", lambda n: ("eyJ" + "A" * 10) * n, 20_000, True),
        ("glued _eyJ", lambda n: ("_eyJ" + "A" * 50 + "_") * n, 20_000, True),
        ("PEM label, no suffix", lambda n: "-----BEGIN " * n, 20_000, True),
        ("url: no userinfo colon",
         lambda n: ("postgres://" + "A" * 600 + " ") * n, 4_000, True),
        ("url: password run all @",
         lambda n: ("postgres://u:" + "@" * 200 + " ") * n, 4_000, True),
        ("url: host run, no @",
         lambda n: ("postgres://u:p@" + "A" * 600 + " ") * n, 4_000, True),
        ("url: dense ://", lambda n: "://" * n, 100_000, True),
        # The TypeSafe rule is the shape this test exists for: two greedy
        # quantifiers plus an OPTIONAL group carrying its own `\s*`. Body ONE
        # SHORT of the floor (23 hex) — a run of 24+ MATCHES, since the tail is
        # optional — so the quantifier minimum is never reached.
        # Long runs, ~415 kB per family: at 40 characters per unit both finish
        # well under the absolute 1 s floor, so the assertion degenerates to
        # "fast" and cannot certify scaling — and a LONG run behind the anchor is
        # exactly what makes an unbounded class quadratic.
        ("apikey_, one short of the floor, long space run",
         lambda n: (" apikey_" + "a" * 23 + " " * 2048) * n, 200, True),
        # …and the group itself: body satisfied, tail PRESENT but under its floor,
        # so the optional branch is entered and fails, which is the path a naive
        # nested quantifier blows up on. Segment 1 legitimately redacts here.
        ("apikey_, tail under its floor, long space run",
         lambda n: (" apikey_" + "a" * 24 + "_" + "b" * 4 + " " * 2048) * n, 200, False),
    )

    def scan(name: str, build, n: int, spared: bool) -> tuple[float, float]:
        """One scan of the family at ``n`` units -> ``(cpu_s, wall_s)``."""
        text = build(n)
        started_wall, started_cpu = time.perf_counter(), time.process_time()
        redacted, counts = redact_secrets(text)
        wall = time.perf_counter() - started_wall
        cpu = time.process_time() - started_cpu
        if spared:
            assert counts == {}, f"{name}: redacted a non-credential"
            assert redacted == text, f"{name}: text was modified"
        else:
            assert counts.get("typesafe_api_key") == n, (
                f"{name}: expected one segment-1 marker per unit, got {counts}")
            # the under-floor tail is KEPT (it is not a match), so every unit now
            # reads `[REDACTED:typesafe_api_key]_bbbb` — pin that, or the family
            # could be "not spared" while redacting something else entirely.
            assert redacted.count("[REDACTED:typesafe_api_key]_bbbb") == n, (
                f"{name}: the under-floor tail was not left intact")
        return cpu, wall

    def within_bound(one: float, two: float) -> bool:
        return two < max(one * _SCALING_BOUND, 1.0)

    for name, build, units, spared in families:
        one_cpu, one_wall = scan(name, build, units, spared)
        two_cpu, two_wall = scan(name, build, units * 2, spared)
        if not within_bound(one_cpu, two_cpu):
            # Confirm before failing (see the docstring): one pair of samples is
            # not evidence on a shared runner, two agreeing pairs are.
            retry_one_cpu, retry_one_wall = scan(name, build, units, spared)
            retry_two_cpu, retry_two_wall = scan(name, build, units * 2, spared)
            if within_bound(retry_one_cpu, retry_two_cpu):
                one_cpu, two_cpu = retry_one_cpu, retry_two_cpu
                one_wall, two_wall = retry_one_wall, retry_two_wall
        assert within_bound(one_cpu, two_cpu), (
            f"{name}: scan does not scale linearly — CPU {one_cpu:.3f}s for "
            f"{units} units → {two_cpu:.3f}s for 2x input "
            f"({two_cpu / max(one_cpu, 1e-9):.2f}x, twice in a row; wall "
            f"{one_wall:.3f}s → {two_wall:.3f}s is REPORTED, never asserted — "
            "on a loaded host wall is contention, not scan cost). A rule is "
            "re-scanning the tail from every candidate start")

    # And the recall half of the same trade: bounding per-candidate work must
    # NOT be bought by narrowing a lookbehind past a real body character. A JWT
    # glued after `_`/`-` is a real credential (cycle 1 dropped it).
    jwt = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
           ".eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "A" * 43)
    for pre in ("_", "-", " ", "=", '"'):
        out, counts = redact_secrets(f"token {pre}{jwt}")
        assert jwt not in out, (
            f"a JWT glued after {pre!r} leaked — the lookbehind was narrowed "
            "past a real base64url body character to buy scan speed")
        assert counts.get("jwt") == 1, pre


def test_redaction_is_idempotent_under_the_capture_double_pass():
    """The capture path scrubs the same turn twice (embedding batch + write).

    A marker must not be re-matched or double-counted, or the stored count and
    the text would depend on how many times the helper ran.
    """
    turn = ("[" + "user" + "] use sk-proj-" + _fill(64)
            + " and Authorization: Bearer " + _fill(32))
    once, c1 = redact_secrets(turn)
    twice, c2 = redact_secrets(once)
    assert once == twice
    assert c1 == {"openai_api_key": 1, "bearer_token": 1}
    # Second pass: unchanged text AND no new counts — the marker is not a
    # re-match, so the writer's recomputation cannot inflate the recorded count.
    assert c2 == {}
    assert redact_secrets(once)[0].count("[REDACTED:") == 2


# ── #6158: the rule list is tied to the MINT SITES, not to memory ───────────
#
# The root cause of #6158 is not the three missing prefixes — it is that
# `_SECRET_SHAPES` has NO exhaustiveness guard: every rule so far was added
# AFTER the fact, by hand, in response to a finding, so the next family added to
# `oauth.py`/`hosted_api.py` re-opens the gap silently. These tests convert
# "someone remembers" into a red test.

_MINT_MODULES: tuple[str, ...] = (
    "tortoise/oauth.py",       # oat_, ort_, ct_, cs_
    "tortoise/hosted_api.py",  # st_, AND tt_/tk_ — the tenant API key
    "tortoise/sdk.py",         # tt_/tk_ — the SDK mints the same key
    # #9599: the session id's ONE mint home. It moved here from three inline
    # copies (sdk.py x2 + hosted_api.py), and this scan FAILED the moment it
    # did — the declared non-secret ``session_`` prefix suddenly had no mint
    # site in any scanned module. That is the pin working: a mint that leaves
    # the scanned set is a blind spot, so the module follows the mint.
    "tortoise/ids.py",         # session_
    # #15262: the WEBHOOK signing secret. It was outside every scanned module
    # while its family (`whsec_`) already had a rule — so a change to its body
    # alphabet could (and, in this issue's first cut, did) walk out from under
    # the redactor with no test able to see it: a `token_urlsafe` body carries
    # `-`/`_`, which the rule's `[A-Za-z0-9]` class stops at, leaving the tail
    # in cleartext. Registered here so the mint site is graded like the others.
    "tortoise/webhook_delivery.py",  # whsec_
    # #16026 moved the refusal support reference (`err_`) here; the module
    # follows the mint so the declared non-secret stays graded.
    "tortoise/hosted_errors.py",  # err_
)

#: The prefixes the product mints as CREDENTIALS — each must have a rule.
_CREDENTIAL_PREFIXES = ("tt_", "tk_", "oat_", "ort_", "ct_", "cs_", "st_",
                        "whsec_")

#: The full CHARACTER CLASS each family's body is drawn from — EVERY member, not
#: a representative sample. The probe below is built from this, so a class that
#: loses one member must go red: with a 6-character sample, dropping a single
#: subcategory (`q`) slipped past 48% of runs (found in review).
#: ⛔ `_has_a_rule` is also checked against a DETERMINISTIC body built from this,
#: because a body taken from the generator is a SAMPLE. Measured in review: over
#: 2,000 runs, narrowing the url-safe class to alnum was missed ~26% of the time
#: (a random 43-char `token_urlsafe` body contains no `-`/`_` about that often),
#: and the CASES rows use `_fill(43)` over alphanumerics, so the shipped suite
#: pinned that alphabet nowhere.
_BODY_ALPHABETS = {
    "tt_": "0123456789abcdef",
    "tk_": "0123456789abcdef",
    "st_": "0123456789abcdef",
    # #15262: `whsec_` is minted as `secrets.token_hex(32)` — 64 lowercase hex
    # chars, the same 256 bits Stripe's 32 random bytes are. Declared here so a
    # later mint that widens the alphabet (e.g. `token_urlsafe`) reds against the
    # `[A-Za-z0-9]` class of its rule instead of silently truncating redaction.
    "whsec_": "0123456789abcdef",
    # `-_` FIRST, not last: the probe takes the FIRST `width` characters of the
    # repeated alphabet, and `width` is 43 — so with the specials appended they
    # fell outside the window and the alnum narrowing still slipped through. The
    # classes are `[A-Za-z0-9_-]` (64 members) and this string is all 64.
    "oat_": "-_" + string.ascii_letters + string.digits,
    "ort_": "-_" + string.ascii_letters + string.digits,
    "ct_": "-_" + string.ascii_letters + string.digits,
    "cs_": "-_" + string.ascii_letters + string.digits,
}


def _alphabet_probes(prefix: str, width: int) -> tuple[str, ...]:
    """Bodies whose UNION covers every member of the family's class.

    ⛔ ONE BODY IS NOT ENOUGH. The url-safe class has 64 members and the url-safe
    width is 43, so a single 43-character body covers only the first 43 — and a
    class that dropped one of the remaining 21 (`0123456789PQRSTUVWXYZ`) escaped
    the guard about half the time. Rotating the start point fills the union.
    """
    alphabet = _BODY_ALPHABETS[prefix]
    if width >= len(alphabet):
        return ((alphabet * (width // len(alphabet) + 1))[:width],)
    count = -(-len(alphabet) // width)  # ceil
    return tuple((alphabet[i * width:] + alphabet[:i * width])[:width]
                 for i in range(count))

#: The shortest run of a body that counts as a surviving fragment. A rule that
#: swallows only part of a value leaves the rest in cleartext, and a surviving
#: run this long is a leak even though the WHOLE body string is no longer
#: present.
#: ⚠️ This is a THRESHOLD, not a proof of absence: a rule can still leave up to
#: `_LEAK_WINDOW - 1` characters of a body behind and pass. Stated here because
#: the assertion that uses it reads as "nothing survives", which would over-claim.
_LEAK_WINDOW = 8

#: Randomness-minted prefixed values that are NOT credentials, with the reason.
#: The scanner cannot tell a secret from an opaque identifier — both are drawn
#: from `uuid4().hex` — so those it finds must be either RULED or declared here.
#: Neither path is allowed to be silent.
_NON_SECRET_PREFIXES = {
    "session_": "opaque session identifier (uuid4 hex, truncated to 12)",
    "g_": "graph identifier (uuid4 hex truncated to 16, or a sha256 digest)",
    # #15356: the quotable reference a tenant-facing refusal answers with, so a
    # report quoting it can be matched to the server-side log line carrying the
    # foreign fault's text (`hosted_api._error_ref`). It names a failure, never
    # grants access, and it is deliberately short and non-secret — declaring it
    # here is what keeps "every minted prefix is RULED or DECLARED" true.
    "err_": "refusal support reference (uuid4 hex, truncated to 12) — not a secret",
}

def _new_token_body() -> str:
    """The body ``tortoise/oauth.py::_new_token`` appends to every prefix.

    ``_new_token("")`` is exactly ``secrets.token_urlsafe(32)`` — the prefix is
    concatenated, so an empty one yields the body alone. Read rather than typed so
    a change in that helper is a test failure, not a silent staleness.
    """
    from tortoise.oauth import _new_token

    return _new_token("")


def test_the_cs_rule_leaves_STRIPE_checkout_ids_alone():
    """`cs_` is a Tortoise OAuth client secret; Stripe uses the same prefix.

    `cs_test_...`/`cs_live_...` are documented Stripe checkout-session
    identifiers, not credentials, so the rule negates the SEGMENT. Pinned
    because that lookahead is the whole reason the rule is safe to add: without
    this test, deleting it reddens nothing (found in review).
    """
    for stripe_id in ("cs_test_" + "a1B2c3D4e5F6" * 4,
                      "cs_live_" + "a1B2c3D4e5F6" * 4):
        out, counts = redact_secrets("id=" + stripe_id + " end")
        assert not counts, (stripe_id[:8], counts)
        assert stripe_id in out
    real = "cs_" + secrets.token_urlsafe(32)
    out, counts = redact_secrets("secret=" + real + " end")
    assert counts.get("tortoise_oauth_client_secret"), counts
    assert real not in out


def _apply_slice(node: ast.AST, parent: ast.AST | None, body: str) -> str:
    """Truncate `body` when `node` is the value of a constant `[:N]` subscript.

    The slice must wrap the HELPER EXPRESSION ITSELF. A slice anywhere else in
    the tail belongs to a different value: `f"zz_{d['k'][:5] + uuid4().hex}"`
    mints 32 hex, and reading the unrelated `[:5]` measured 5 — certifying a rule
    that left the real value in cleartext (found in review).
    """
    if (isinstance(parent, ast.Subscript) and parent.value is node
            and isinstance(parent.slice, ast.Slice)):
        upper = parent.slice.upper
        if isinstance(upper, ast.Constant) and isinstance(upper.value, int):
            return body[:upper.value]
    return body


def _body_from_helpers(node: ast.AST) -> str | None:
    """The REAL body this subtree draws, or None if it names no known helper.

    ⛔ THE BODY COMES FROM THE SITE'S OWN HELPER AND ARGUMENT. Cycle 1 hardcoded
    this at 128 hex and cycle 2 at 64; in both, a change in the mint site's width
    left the guard green while real tokens leaked. Calling the helper the SITE
    names, with the argument the SITE passes, is what closes that.

    ⛔ EVERY HELPER IN THE SUBTREE CONTRIBUTES, concatenated — and each match is
    consumed (`uuid4().hex` is not also counted as a bare `uuid4()`). A body
    assembled from two helpers (`token_hex(16) + token_hex(16)`) is 64; stopping
    at the first measured 32 and certified a rule that left half the value in
    cleartext (found in review).
    """
    parts: list[str] = []

    def visit(n: ast.AST, parent: ast.AST | None) -> None:
        if isinstance(n, ast.Attribute) and n.attr == "hex":
            base = getattr(n.value, "func", None)
            if (getattr(base, "attr", None) or getattr(base, "id", None)) == "uuid4":
                parts.append(_apply_slice(n, parent, uuid.uuid4().hex))
                return
        if isinstance(n, ast.Call):
            name = getattr(n.func, "id", None) or getattr(n.func, "attr", None)
            if name in ("token_hex", "token_urlsafe") and len(n.args) == 1:
                arg = n.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, int):
                    body = (secrets.token_hex(arg.value) if name == "token_hex"
                            else secrets.token_urlsafe(arg.value))
                    parts.append(_apply_slice(n, parent, body))
                    return
            if name == "uuid4":
                # `str(uuid.uuid4())` is 36 chars with dashes; `.hex` is 32. The
                # bare call is the 36 shape — returning the hex shape for both
                # measured 32 where the site mints 36 (found in review).
                parts.append(_apply_slice(n, parent, str(uuid.uuid4())))
                return
        for child in ast.iter_child_nodes(n):
            visit(child, n)

    visit(node, None)
    return "".join(parts) or None


#: Name fragments that mark a body as coming from a RANDOMNESS primitive. A
#: credential body is generated, not derived, so an unrecognized call drawn from
#: one of these is a mint this scanner cannot resolve. The fragments are what
#: keep the fail-closed rule PRECISE: `pt_{content_hash(...)}` and
#: `install_probe_{body.attr}` interpolate values too, but neither is a secret.
_RANDOMNESS_FRAGMENTS = ("token", "uuid", "urandom", "rand")


def _draws_randomness(node: ast.AST) -> bool:
    """True when this subtree calls something that looks like a randomness source."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Call):
            name = getattr(inner.func, "id", None) or getattr(inner.func, "attr", None) or ""
            if any(frag in name for frag in _RANDOMNESS_FRAGMENTS):
                return True
    return False


def test_the_signup_rule_matches_what_the_product_ACCEPTS():
    """#6158 review: the rule must be as WIDE as the product's own acceptance.

    `hosted_api.py` lowercases a user-entered signup token BEFORE its format gate
    — deliberately, so that "a copy-pasted token with uppercase hex must resolve
    to the same org". An uppercase form is therefore a VALID recovery credential,
    and a lowercase-only rule stored it verbatim with `capture_redactions: 0`:
    the #6158 failure mode, one case-flip from the covered form.

    ⚠️ SCOPE: this binds the RULE, not the product's acceptance. The first
    assertion applies the product's normalization (its format gate to the LOWERED
    value) by hand — the handler's `signup_token.lower()` calls are inline in
    `hosted_api.py`, not a function this test can call, so DELETING them would
    not redden this test. It pins that the rule is wide enough for the form the
    gate accepts; the gate's own normalization is not pinned here.
    """
    from tortoise.hosted_api import _SIGNUP_TOKEN_RE

    minted = "st_" + secrets.token_hex(32)           # always lowercase at mint
    pasted = "ST_" + secrets.token_hex(32).upper()   # what a user may paste
    assert _SIGNUP_TOKEN_RE.match(pasted.lower()), (
        "the product no longer accepts a lowercased uppercase-hex signup token; "
        "re-derive whether `(?i)` is still the right width for this rule")
    for form in (minted, pasted, minted.upper()):
        out, counts = redact_secrets("token=" + form + " end")
        assert counts.get("tortoise_signup_token"), (form[:3], counts)
        assert form not in out and form[3:] not in out, form[:3]


def _const_prefixes(value: ast.AST) -> tuple[str, ...]:
    """Every string this expression can evaluate to, when it is a prefix."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return (value.value,)
    if isinstance(value, ast.IfExp):
        return _const_prefixes(value.body) + _const_prefixes(value.orelse)
    if isinstance(value, ast.BoolOp):
        return tuple(s for v in value.values for s in _const_prefixes(v))
    return ()


def _collect_prefix_names(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    """name -> every string it is assigned OR defaults to.

    ⛔ THE MOST PRIVILEGED KEY IS MINTED THROUGH A NAME. `hosted_api.py` writes
    ``prefix = "tk_" if (final_scopes or graph_id) else "tt_"`` and then
    ``f"{prefix}{uuid.uuid4().hex}"``; the SDK mints via
    ``def apikey_create(..., prefix: str = "tt_", ...)``. A scanner that knew
    only literal f-string heads saw `tt_` and never `tk_`, so the SCOPED key was
    covered only by the accident that one regex happens to read ``(?:tt|tk)``:
    narrowing it to `tt_` leaked `tk_` while this guard stayed green. Found in
    review, independently, by two reviewers.
    """
    names: dict[str, list[str]] = {}

    def add(name: str, value: ast.AST) -> None:
        for got in _const_prefixes(value):
            names.setdefault(name, [])
            if got not in names[name]:
                names[name].append(got)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    add(target.id, node.value)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            if args.defaults:
                for arg, default in zip(positional[-len(args.defaults):], args.defaults,
                                        strict=True):
                    add(arg.arg, default)
            for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
                if default is not None:
                    add(arg.arg, default)
    return {name: tuple(values) for name, values in names.items()}


def _prefixes_of_head(
    head: ast.AST, names: dict[str, tuple[str, ...]],
) -> tuple[str, ...] | None:
    """Prefixes this f-string head contributes; ``None`` if it is not one of ours.

    ``None`` means "not a credential-prefix shape" (skip it); an EMPTY tuple means
    "it IS one, but its prefix could not be resolved".

    ⚠️ The caller fails closed on an empty tuple only when the token is the FIRST
    tail (`f"{prefix}{uuid4().hex}"`). A token later in the template
    (`f"{prefix}_{uuid4().hex}"` — prefix name, a literal `_`, then the token) is
    SKIPPED SILENTLY, because nothing there marks the leading value as a prefix.
    No such LATER-TAIL credential site exists today — a scan of `tortoise/*.py`
    finds none, and the two FormattedValue-headed mints that do exist
    (`hosted_api.py:8924` and `sdk.py:17940`) both put the token FIRST, so both
    resolve — but the limit is real: "fails closed" does not cover it.
    """
    if isinstance(head, ast.Constant) and isinstance(head.value, str):
        return (head.value,) if head.value.endswith("_") else None
    if isinstance(head, ast.BinOp) and isinstance(head.op, ast.Add):
        # `"zz_" + token_hex(16) + token_hex(16)` nests LEFT, so the prefix is
        # the innermost left operand. Not recursing skipped the whole site.
        return _prefixes_of_head(head.left, names)
    if isinstance(head, ast.FormattedValue):
        inner = head.value
        if isinstance(inner, ast.Name):
            if inner.id not in names:
                return ()  # an unknown prefix name is unresolved, not skipped
            return tuple(p for p in names[inner.id] if p.endswith("_")) or None
        # An ATTRIBUTE or SUBSCRIPT prefix (`f"{self.prefix}{uuid4().hex}"`) is a
        # mint whose prefix cannot be resolved from here, so it must be
        # UNRESOLVED. Returning None made the caller skip it silently — the very
        # escape this function promises cannot happen (found in review).
        return ()
    if isinstance(head, ast.Name):
        if head.id not in names:
            return ()
        return tuple(p for p in names[head.id] if p.endswith("_")) or None
    if isinstance(head, (ast.Attribute, ast.Subscript)):
        return ()
    return None


def _resolve_prefix(
    arg: ast.AST | None, names: dict[str, tuple[str, ...]],
) -> tuple[str, ...] | None:
    """The prefix(es) this argument can carry, or None when unresolvable.

    ``None`` is a FAILURE at the call site, not an omission — see ``_mint_sites``.
    """
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return (arg.value,)
    if isinstance(arg, ast.Name) and arg.id in names:
        return names[arg.id]
    return None


def _mint_sites(source: str) -> dict[str, tuple[str, ...]]:
    """prefix -> the REAL minted bodies, read from the parsed tree.

    The shapes in use: ``_new_token("<prefix>")`` — resolving a constant passed
    BY NAME, as ``ACCESS_TOKEN_PREFIX``/``REFRESH_TOKEN_PREFIX`` are — the signup
    token's ``f"<prefix>{token_hex(32)}"``, the tenant API key's
    ``f"<prefix>{uuid.uuid4().hex}"``, and the scoped variant that supplies the
    prefix through a NAME.

    Parsing rather than scanning text is load-bearing in BOTH directions: a
    prefix merely NAMED in a comment or docstring is not a mint site, and a mint
    this scanner RECOGNIZES but cannot resolve is a FAILURE rather than a silent
    omission.

    ⛔ LIMIT, stated so it is not mistaken for exhaustiveness. NOT claimed and
    NOT checked: a body built through an intermediate variable (``b =
    token_hex(32)`` then ``f"zz_{b}"``); a body drawn from a helper this scanner
    does not model (``f"g_{_short_id()}"``, live in the tree today); and any
    module outside ``_MINT_MODULES``. The set pin makes a NEW prefix visible only
    when it is minted in one of the claimed shapes, inside a scanned module — a
    family arriving any other way has to be added deliberately. Only the shapes
    above are claimed.
    """
    found: dict[str, list[str]] = {}
    unresolved: list[str] = []

    tree = ast.parse(source)
    names = _collect_prefix_names(tree)
    # ⛔ THE GENERATOR IS NOT A SITE. `_new_token` itself is written
    # `return prefix + secrets.token_urlsafe(32)` — its `prefix` parameter has no
    # default, so it cannot be resolved, and treating it as an unresolved SITE
    # would fail the whole scan on the very helper whose CALLERS are the sites.
    # Its callers are enumerated by the `Call` branch below.
    helper_nodes: set[int] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == "_new_token":
            helper_nodes.update(id(inner) for inner in ast.walk(fn))
    # ⛔ SUB-EXPRESSIONS BELONG TO THEIR CONTAINER, so the walk must consider only
    # top-level expressions. A `BinOp` inside an f-string is part of that
    # f-string's body, not a site of its own (visiting it failed the whole scan
    # closed on `f"zz_{d['k'][:5] + uuid4().hex}"`), and the inner `BinOp` of
    # `a + b + c` is part of the outer one (visiting both double-counted the
    # body: `"zz_" + token_hex(16) + token_hex(16)` measured [32, 32] where the
    # site mints 64). Both found in review.
    nested: set[int] = set()
    for js in (n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)):
        for part in js.values:
            if isinstance(part, ast.FormattedValue):
                nested.update(id(x) for x in ast.walk(part.value))
    nested.update(id(n.left) for n in ast.walk(tree) if isinstance(n, ast.BinOp))
    oauth_body = None
    for node in ast.walk(tree):
        if id(node) in helper_nodes or id(node) in nested:
            continue
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name != "_new_token":
                continue
            # Positional `_new_token("oat_")` OR keyword `_new_token(prefix=…)`.
            arg = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "prefix"), None)
            resolved = _resolve_prefix(arg, names)
            if resolved is None:
                unresolved.append(ast.dump(node)[:120])
            else:
                if oauth_body is None:
                    oauth_body = _new_token_body()
                for prefix in resolved:
                    found.setdefault(prefix, []).append(oauth_body)
        elif isinstance(node, ast.JoinedStr) and node.values:
            tails = list(node.values[1:])
            heads = _prefixes_of_head(node.values[0], names)
            if heads is None:
                continue
            # ⛔ CONCATENATE EVERY TAIL — do not stop at the first helper. A body
            # may be assembled from more than one: `f"zz_{token_hex(16)}"`
            # `{token_hex(16)}` mints 64 hex, and taking only the first measured
            # 32, certifying a rule that leaves the other half in cleartext
            # (found in review).
            parts: list[str] = []
            has_helper = False
            unresolved_tail = False
            for t in tails:
                if isinstance(t, ast.Constant) and isinstance(t.value, str):
                    parts.append(t.value)
                    continue
                raw = _body_from_helpers(t)
                if raw is None:
                    unresolved_tail = _draws_randomness(t)
                    break
                has_helper = True
                parts.append(raw)
            # A token DIRECTLY behind an unknown prefix name
            # (`f"{prefix}{uuid4().hex}"`) is an unresolved mint. Requiring the
            # token to be the FIRST tail is what keeps that narrow: a token
            # merely APPEARING in a template (`f"{t}: {token_hex(32)}"`) has a
            # constant first tail and is not a prefix shape at all — treating it
            # as one failed the whole scan closed on ordinary formatting strings.
            joins_head = (
                bool(tails)
                and not isinstance(tails[0], ast.Constant)
                and _body_from_helpers(tails[0]) is not None
            )
            if unresolved_tail or (joins_head and not heads):
                unresolved.append(ast.dump(node)[:120])
            elif heads and parts and has_helper:
                for prefix in heads:
                    found.setdefault(prefix, []).append("".join(parts))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            # `"zz_" + token_urlsafe(32)` — the non-f-string spelling — and the
            # same with the prefix in a NAME: `P + token_urlsafe(32)`.
            heads = _prefixes_of_head(node.left, names)
            if heads is None:
                continue
            # The body is the WHOLE node, not just `right`: for the nested
            # `"zz_" + token_hex(16) + token_hex(16)` the first helper is in the
            # left operand, which is skipped as a site of its own.
            raw = _body_from_helpers(node)
            body = raw
            if body is not None and heads:
                for prefix in heads:
                    found.setdefault(prefix, []).append(body)
            elif _draws_randomness(node.right):
                unresolved.append(ast.dump(node)[:120])
    if unresolved:
        raise AssertionError(
            "this scanner cannot resolve these mint sites, so it cannot prove "
            "they are ruled — extend the scanner rather than letting a family "
            "escape unseen: " + "; ".join(unresolved))
    return {prefix: tuple(dict.fromkeys(bodies)) for prefix, bodies in found.items()}


def _edge_tt_body_width() -> int:
    """The width of the `tt_` body the Supabase Edge function mints.

    That function is TypeScript, so the AST scan cannot see it — yet it mints the
    SAME `tt_` family, with 64 hex (32 bytes) rather than the 32 the Python sites
    use. A floor of exactly `{32}` would leak it with every test green, so its
    width is read from the file and folded into the pin. (Found in review: the
    guard pinned `{32}` while a deployed mint site mints 64.)
    """
    src = (_REPO / "supabase/functions/tenant-provision/index.ts").read_text(
        encoding="utf-8")
    match = re.search(r"new Uint8Array\((\d+)\);.{0,300}?const apiKeyHex", src,
                      re.DOTALL)
    assert match, ("the Edge tenant-provision mint shape changed; re-derive the "
                   "tt_ body width rather than trusting the pin")
    assert re.search(r"apiKey = `tt_\$\{apiKeyHex\}`", src), (
        "the Edge provisioner no longer mints a tt_ key; re-derive this pin")
    return int(match.group(1)) * 2


def test_every_minted_body_width_is_pinned_from_the_mint_sites():
    """Every minted body's width, read off the SITE — the rules' floors depend on it.

    A `{N,}` floor is safe only while the minted body is at least N wide, so the
    widths are pinned here and derived by parsing the sites rather than typed in.
    If a mint helper or its argument changes, this fails and the floors must be
    re-derived deliberately.
    """
    widths: dict[str, set[int]] = {}
    for rel in _MINT_MODULES:
        source = (_REPO / rel).read_text(encoding="utf-8")
        for prefix, bodies in _mint_sites(source).items():
            if prefix in _CREDENTIAL_PREFIXES:
                widths.setdefault(prefix, set()).update(len(body) for body in bodies)
    # The Edge provisioner mints the SAME tt_ family with a DIFFERENT width.
    widths.setdefault("tt_", set()).add(_edge_tt_body_width())
    assert widths == {"tt_": {32, 64}, "tk_": {32}, "oat_": {43}, "ort_": {43},
                      "ct_": {43}, "cs_": {43}, "st_": {64},
                      # #15262: the webhook signing secret, `secrets.token_hex(32)`
                      # — 64 hex chars = 256 bits. It is in this table because the
                      # mint is now scanned; a width change here has to be a
                      # deliberate edit that re-reads the rule's `{16,}` floor.
                      "whsec_": {64}}, widths


def _has_a_rule(prefix: str, bodies: tuple[str, ...]) -> bool:
    """True when SOME rule removes the WHOLE body of the value at this prefix.

    ⛔ WHOLE BODY, NOT MERELY THE CONCATENATION — AND NOT MERELY THE WHOLE BODY.
    `body not in out` is already satisfied by a rule that swallows only the FIRST
    HALF of the value and leaves the tail in cleartext: the string that survives
    is shorter than the body, so a substring test misses it (#5470's class, and
    the assertion this guard exists to enforce). Any surviving RUN long enough to
    be a meaningful fragment therefore fails the check — verified by mutating a
    real rule to cover 16 of the tenant key's 32 hex characters, which this now
    rejects.
    """
    for body in bodies:
        value = prefix + body
        out, _ = redact_secrets("value=" + value + " end")
        if value in out:
            return False
        if len(body) >= _LEAK_WINDOW and any(
                body[i:i + _LEAK_WINDOW] in out
                for i in range(len(body) - _LEAK_WINDOW + 1)):
            return False
    return True


def test_the_scanner_resolves_the_other_ways_a_prefix_can_be_spelled():
    """The non-idiomatic spellings that were silently missed in review."""
    assert set(_mint_sites('p = "zz_" + secrets.token_urlsafe(32)\n')) == {"zz_"}
    assert set(_mint_sites('x = _new_token(prefix="qq_")\n')) == {"qq_"}
    # `uuid4().hex` — the tenant API key's shape, named by none of the token
    # helpers. This is the spelling that hid `tt_` from the first cut.
    found = _mint_sites('k = f"zz_{uuid.uuid4().hex}"\n')
    assert set(found) == {"zz_"} and len(next(iter(found.values()))[0]) == 32
    # ⛔ THE VARIABLE-PREFIX SHAPE. `tk_` — the SCOPED, more privileged key — is
    # minted as `prefix = "tk_" if scoped else "tt_"` then
    # `f"{prefix}{uuid.uuid4().hex}"`. The literal `tt_` sites kept this guard
    # green while `tk_` was enumerated nowhere, so narrowing the rule to `tt_`
    # leaked it. Pinned in both spellings: a same-function assignment, and the
    # SDK's parameter default (`def apikey_create(..., prefix: str = "tt_")`).
    found = _mint_sites('prefix = "tk_" if scoped else "tt_"\n'
                        'k = f"{prefix}{uuid.uuid4().hex}"\n')
    assert set(found) == {"tk_", "tt_"}, found
    found = _mint_sites('def mint(org, prefix="tt_"):\n'
                        '    return f"{prefix}{uuid.uuid4().hex}"\n')
    assert set(found) == {"tt_"}, found
    # A prefix name the scanner cannot resolve is UNRESOLVED, not skipped.
    with pytest.raises(AssertionError, match="cannot resolve"):
        _mint_sites('k = f"{mystery_prefix}{secrets.token_hex(32)}"\n')


def test_the_scanner_fails_closed_on_a_mint_it_cannot_resolve():
    """A mint the scanner cannot resolve must ERROR, not be skipped quietly.

    `token_bytes` is a real randomness primitive the scanner does not recognize
    as a body source — exactly the shape a seventh family would arrive in — so it
    must fail closed rather than be dropped.
    """
    fabricated = (
        'k = f"zz_{secrets.token_bytes(32).hex()}"\n'
    )
    with pytest.raises(AssertionError, match="cannot resolve"):
        _mint_sites(fabricated)


def test_the_fail_closed_rule_does_not_fire_on_a_NON_secret_interpolation():
    """The rule above must stay PRECISE, or it would red the real tree.

    This codebase has many `_`-headed f-strings that interpolate non-secret
    values (`f"pt_{content_hash(...)}"`, `f"install_probe_{body.attr}"`). A
    credential body comes from a randomness primitive; a hash or an attribute
    does not. Both are pinned here because an over-broad fail-closed rule is a
    guard that reds everything, which is as useless as one that reds nothing.
    """
    assert _mint_sites('k = f"pt_{content_hash(blob)}"\n') == {}
    assert _mint_sites('k = f"install_probe_{resp.body}"\n') == {}


def test_the_mint_site_scanner_reports_a_prefix_that_has_no_rule():
    """The guard must be able to FAIL — twice over.

    A scanner that always returns ``set()`` and a ``_has_a_rule`` that always
    returns True would each make the exhaustiveness test below green while
    covering nothing — the "a test that cannot fail" defect this repo has been
    bitten by. Both halves are pinned against a fabricated source.
    """
    fabricated = (
        "def _new_token(prefix):\n"
        "    return prefix\n"
        'OTHER_PREFIX = "zzbogus_"\n'
        'client = _new_token(OTHER_PREFIX)\n'
    )
    assert set(found_has_no := _mint_sites(fabricated)) == {"zzbogus_"}
    assert not _has_a_rule("zzbogus_", found_has_no["zzbogus_"])


def test_the_scanner_ignores_a_prefix_that_is_only_NAMED_in_prose():
    """A prefix mentioned in a comment or docstring is NOT a mint site."""
    fabricated = (
        "# the oat_ prefix is minted elsewhere\n"
        '\"\"\"Docstrings mentioning st_ and cs_ are not mint sites.\"\"\"\n'
        "x = 1\n"
    )
    assert _mint_sites(fabricated) == {}


def test_every_credential_the_product_mints_has_a_redaction_rule():
    """#6158: every prefix minted IN THE SCANNED MODULES must have a rule.

    This is the mechanism whose ABSENCE let ``oat_``/``ort_``/``st_`` — and, on
    the first cut of this PR itself, ``tt_``/``tk_`` — ship with no rule at all
    while every test stayed green: the rule list was maintained by hand and
    nothing derived it from the producers. When a value slips through, the turn
    is stored verbatim with ``capture_redactions: 0`` — the exact fail-open path
    #4911 was filed for.
    """
    sites: dict[str, str] = {}
    bodies: dict[str, tuple[str, ...]] = {}
    for rel in _MINT_MODULES:
        source = (_REPO / rel).read_text(encoding="utf-8")
        for prefix, minted in _mint_sites(source).items():
            sites[prefix] = rel
            bodies[prefix] = tuple(dict.fromkeys(bodies.get(prefix, ()) + minted))
    # Vacuity check first: if the scanner ever stops matching, an empty dict
    # would satisfy the assertion below while proving nothing.
    assert sites, ("the mint-site scanner found NO credential prefixes in "
                   f"{_MINT_MODULES} — it has stopped scanning")
    # Pin the discovered set so a REMOVED mint site is visible too: a
    # one-directional guard would let the set shrink towards empty unnoticed,
    # and adding a family must be a deliberate edit here. Every minted prefix is
    # RULED or EXPLICITLY non-secret — the scanner cannot tell a credential from
    # an opaque identifier, so a new one cannot arrive unnoticed either way.
    assert set(sites) == set(_CREDENTIAL_PREFIXES) | set(_NON_SECRET_PREFIXES), (
        f"minted prefixes changed to {sorted(sites)}; each is either a credential "
        "needing a rule in _SECRET_SHAPES or a non-secret needing a line in "
        "_NON_SECRET_PREFIXES")
    # The Edge provisioner mints the SAME tt_ family from TypeScript, so the
    # AST scan cannot see it — but a rule must cover ITS width too, or a deployed
    # key leaks while this Python-only check stays green. (Found in review: the
    # pin said {32} while `supabase/functions/tenant-provision` mints 64 hex.)
    bodies["tt_"] = tuple(dict.fromkeys(
        bodies["tt_"] + ("0" * _edge_tt_body_width(),)))
    # Deterministic ALPHABET coverage. The bodies above come from the generator,
    # so whether they happen to include `-`/`_` is a coin flip; a rule narrowed to
    # alnum therefore passed ~74% of runs (found in review).
    for prefix in _CREDENTIAL_PREFIXES:
        bodies[prefix] = tuple(dict.fromkeys(
            bodies[prefix]
            + tuple(p for b in bodies[prefix]
                    for p in _alphabet_probes(prefix, len(b)))))
    unruled = sorted(f"{p} (minted in {sites[p]})" for p in _CREDENTIAL_PREFIXES
                     if not _has_a_rule(p, bodies[p]))
    assert not unruled, (
        "these credential prefixes are MINTED by the product but no rule in "
        "_SECRET_SHAPES redacts them, so a value pasted into a captured turn is "
        "stored verbatim — add a rule with the family's OWN body width and a "
        "CASES row:\n  " + "\n  ".join(unruled))
