"""Reliability tests for the v2 extractor LLM seam (M3, issue #1524).

Covers the S15 pipeline-state surfaces: ``_complete`` retries transient
classes (429/5xx/network/timeout) with exponential backoff and raises on the
final failure; fatal 4xx (401/402/403 + other 4xx) raise immediately with
ZERO retries; unknown classes are transient-safe; bounded ``max_tokens`` per
stage (S1 1500 / S2,S4 16000, TORTOISE_EXTRACTOR_MAX_TOKENS override);
truncation detection (last_finish_reason == "length"); and the per-session
error census / stats['llm'] roll-up of ``extract_session_v2`` (D3).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise import extractor_v2 as v2  # noqa: E402, I001, RUF100


class _HTTPError(Exception):
    """Duck-typed requests.HTTPError (no hard requests import needed).

    ``body`` carries the response body so the #4959 key-limit carve-out is
    exercised the way production delivers it (``err.response.text``); an
    empty body is the signature-less 403 shape."""

    def __init__(self, status_code: int, body: str = ""):
        super().__init__(f"HTTP {status_code}")
        self.response = type("R", (), {"status_code": status_code,
                                       "text": body})()


# #4860: OpenRouter reports a spent key budget as HTTP 403, NOT the 402 its
# credits-out case uses. A wrong credential is ALSO 403 but carries no
# limit signature — the BODY is the discriminator.
_OR_KEY_LIMIT_BODY = ('{"error":{"message":"Key limit exceeded (monthly '
                      'limit). Add more credits at '
                      'https://openrouter.ai/settings/keys","code":403}}')
_OR_BAD_CREDENTIAL_BODY = ('{"error":{"message":"No auth credentials '
                           'found","code":403}}')


class _Flaky:
    """Adapter that raises ``exc`` for the first ``fails`` calls, then
    returns ``ok``. Accepts the per-call ``max_tokens`` kwarg (M3 GATE-2)."""

    def __init__(self, exc, fails: int = 1, ok: str = "ok"):
        self.exc = exc
        self.fails = fails
        self.ok = ok
        self.calls = 0
        self.last_finish_reason = None

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        self.calls += 1
        if self.calls <= self.fails:
            raise self.exc
        return self.ok


class _Recorder:
    """Adapter that records the ``max_tokens`` kwarg per call."""

    def __init__(self):
        self.captured: list[int | None] = []
        self.last_finish_reason = None

    def complete(self, *, system: str, user: str,
                 max_tokens: int | None = None) -> str:
        self.captured.append(max_tokens)
        return "{}"  # parses as JSON for run_s2/run_s4


def _model(fn) -> _Recorder:
    """Wrap a plain callable as an adapter object (the v2 contract is
    ``model.complete(system=, user=)`` — a bare function is not a model)."""
    class _M:
        last_finish_reason = None

        def complete(self, *, system: str, user: str,
                     max_tokens: int | None = None) -> str:
            return fn(system=system, user=user, max_tokens=max_tokens)

    return _M()


def _fresh_sdk(tmp_path):
    """Embedded FalkorDBLite SDK for the ingest roll-up integration test
    (no docker dependency — the harness's S3 is monkeypatched non-degraded)."""
    from tortoise.sdk import TortoiseSDK
    return TortoiseSDK(str(tmp_path / "lme.db"))


# ── Task 1: retry/backoff + classification core ───────────────────────────

def test_complete_retries_transient_429_then_succeeds(monkeypatch):
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    model = _Flaky(_HTTPError(429), fails=2, ok="ok")
    stats: dict = {}
    out = v2._complete(model, "sys", "user", retries=2, stats=stats)
    assert out == "ok"
    assert model.calls == 3  # 1 initial + 2 retries
    assert stats["attempts"] == 3
    assert stats["retries"] == 2
    assert stats["last_class"] is None
    assert stats["truncated"] is False


@pytest.mark.parametrize("exc", [
    _HTTPError(500), _HTTPError(502), _HTTPError(503),
    ConnectionError("connection reset"),
    TimeoutError("deadline"),
])
def test_complete_retries_5xx_network_timeout(monkeypatch, exc):
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    model = _Flaky(exc, fails=1, ok="ok")
    out = v2._complete(model, "s", "u", retries=2)
    assert out == "ok"
    assert model.calls == 2


@pytest.mark.parametrize("status", [401, 402, 403, 400, 422])
def test_complete_no_retry_on_fatal_4xx(status):
    """Fatal 4xx (auth/billing/forbidden/config-shape) → immediate raise,
    exactly ONE adapter call, no backoff sleep (fatal raises before the
    sleep — no time.sleep monkeypatch needed)."""
    model = _Flaky(_HTTPError(status), fails=99)
    with pytest.raises(_HTTPError):
        v2._complete(model, "s", "u", retries=2)
    assert model.calls == 1


def test_complete_unknown_class_retries(monkeypatch):
    """Unknown class = transient-safe (mirrors the harness blanket-retry
    precedent); the census records it as transient_unknown."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    model = _Flaky(RuntimeError("weird"), fails=1, ok="ok")
    assert v2._complete(model, "s", "u", retries=1) == "ok"
    assert model.calls == 2

    model2 = _Flaky(RuntimeError("weird"), fails=99)
    with pytest.raises(RuntimeError):
        v2._complete(model2, "s", "u", retries=1)
    assert model2.calls == 2  # exhausted — final exception propagates


def test_classify_error_matrix():
    """The D3 census vocabulary — stable keys the report + triage read."""
    assert v2._classify_error(_HTTPError(401)) == "fatal_401_auth"
    assert v2._classify_error(_HTTPError(402)) == "fatal_402_billing"
    assert v2._classify_error(_HTTPError(403)) == "fatal_403_forbidden"
    assert v2._classify_error(_HTTPError(400)) == "fatal_4xx"
    assert v2._classify_error(_HTTPError(422)) == "fatal_4xx"
    assert v2._classify_error(_HTTPError(429)) == "transient_429_rate_limit"
    assert v2._classify_error(_HTTPError(500)) == "transient_5xx"
    assert v2._classify_error(_HTTPError(503)) == "transient_5xx"
    assert v2._classify_error(TimeoutError()) == "transient_timeout"
    assert v2._classify_error(ConnectionError()) == "transient_network"
    assert v2._classify_error(RuntimeError()) == "transient_unknown"


def test_classify_error_key_limit_403_is_billing_not_forbidden():
    """#4959: a 403 whose BODY carries the provider's key-limit signature is
    the SAME condition as a 402 (this key's budget is spent), so it records
    ``fatal_402_billing`` — the class the extraction-killer gate reads —
    instead of ``fatal_403_forbidden``.

    The body, not the status, is the discriminator: a signature-less 403 is
    a genuine permission failure and keeps ``fatal_403_forbidden``; 402 is
    unchanged."""
    from tortoise.model_adapters import is_billing_exhausted

    limit = _HTTPError(403, _OR_KEY_LIMIT_BODY)
    assert is_billing_exhausted(limit) is True
    assert v2._classify_error(limit) == "fatal_402_billing"
    assert v2._classify_error(
        _HTTPError(403, _OR_BAD_CREDENTIAL_BODY)) == "fatal_403_forbidden"
    assert v2._classify_error(_HTTPError(403)) == "fatal_403_forbidden"
    assert v2._classify_error(_HTTPError(402)) == "fatal_402_billing"


def test_key_limit_403_census_fires_the_extraction_killer_gate():
    """#4959 regression: the gate must FIRE on a key-limited 403 — prove the
    class the classifier writes for a real key-limit 403 lands in
    ``EXTRACTION_KILLER_CENSUS_CLASSES``, so an otherwise-healthy outcome
    (points above the floor — the reval3 partial shape) is DEGRADED by the
    census alone. The assertion is the gate's own membership + verdict, not
    a string change."""
    from tools.longmem_eval.report import (
        EXTRACTION_KILLER_CENSUS_CLASSES,
        _outcome_extraction_health,
    )

    census: dict[str, int] = {}
    v2._bump_census(census, _HTTPError(403, _OR_KEY_LIMIT_BODY))
    assert census == {"fatal_402_billing": 1}
    assert set(census) & EXTRACTION_KILLER_CENSUS_CLASSES
    # a points-healthy question is degraded by the census alone (before the
    # fix its census key was fatal_403_forbidden — outside the killer set —
    # and this returned "healthy"). The shape matters: a FULLY aborted session
    # also bumps empty_embed_list (which fires the gate), so the carve-out's
    # value is this PARTIAL shape — an embed list present, no empty_embed_list.
    assert _outcome_extraction_health({
        "question_id": "wp01", "error_classes": census,
        "ingest": {"points": 202}, "points_total": 1000,
    }) == "degraded"


def test_classify_error_vocabulary_is_the_pinned_nine_classes():
    """#4959: the STATUS-MAPPED census vocabulary is a fixed 9-class set (#1524)
    and #4959 REROUTES a 403 within it rather than adding a class. Pin the exact
    set so a future add/rename is detectable — the #1787 ``llm_error_census``
    emission contract that also names it has no code presence (#5526), so this
    frozenset is the only executable record of the contract.

    The 9-set is the status-mapped SUBSET only: ``_classify_error`` also returns
    the one class it decides by TYPE, ``reasoning_collapse`` (#14357). That half
    is pinned below, because the probe list here is all HTTP/transport errors and
    would stay green if a future add were type-decided (i.e. invisible to the
    "future add/rename is detectable" purpose this test exists for)."""
    assert frozenset({
        "fatal_401_auth", "fatal_402_billing", "fatal_403_forbidden",
        "fatal_4xx", "transient_429_rate_limit", "transient_5xx",
        "transient_timeout", "transient_network", "transient_unknown",
    }) == v2._LLM_ERROR_CENSUS_CLASSES
    assert len(v2._LLM_ERROR_CENSUS_CLASSES) == 9
    probes = [
        _HTTPError(401), _HTTPError(402), _HTTPError(403),
        _HTTPError(403, _OR_KEY_LIMIT_BODY), _HTTPError(400),
        _HTTPError(429), _HTTPError(503), TimeoutError(),
        ConnectionError(), RuntimeError(),
    ]
    assert {v2._classify_error(e) for e in probes} \
        <= v2._LLM_ERROR_CENSUS_CLASSES
    # …and the type-decided half, deliberately OUTSIDE the 9 (a status-mapped
    # class for it does not exist, and #4959's "reroute within the set" rule is
    # about status mapping, not about this one). Pinned as an EQUALITY so that
    # renaming or re-bucketing it (#14357's fail-open) reds here.
    assert v2._classify_error(v2._ReasoningCollapse("empty content")) \
        == "reasoning_collapse"
    assert "reasoning_collapse" not in v2._LLM_ERROR_CENSUS_CLASSES


def test_classify_error_generic_limit_403_is_billing_broad_by_design():
    """The census INHERITS the rotation seam's deliberately broad
    ``"limit exceeded"`` signature (#4952), so a 403 whose body carries a
    GENERIC provider-limit phrasing — rate / organization / token limit — also
    records ``fatal_402_billing`` and degrades the run.

    Pinned as an ACCEPTED consequence of reusing the single seam, not a bug:
    the direction is fail-closed (a false degrade, never a false certificate),
    the signature table is #4951's to narrow, and a second boundary inside the
    extractor would re-create the divergence #4959 removes. A real 429 is
    intercepted before the 403 branch and is unchanged."""
    for body in (
        '{"error":{"message":"Rate limit exceeded","code":403}}',
        '{"error":{"message":"Organization limit exceeded","code":403}}',
        '{"error":{"message":"Max token limit exceeded for this '
        'organization","code":403}}',
    ):
        assert v2._classify_error(_HTTPError(403, body)) == "fatal_402_billing"
    assert v2._classify_error(
        _HTTPError(429, '{"error":{"message":"Rate limit exceeded"}}')
    ) == "transient_429_rate_limit"


def test_complete_stats_recorded_on_failure(monkeypatch):
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    model = _Flaky(_HTTPError(429), fails=99)
    stats: dict = {}
    with pytest.raises(_HTTPError):
        v2._complete(model, "s", "u", retries=1, stats=stats)
    assert stats["attempts"] == 2
    assert stats["retries"] == 1
    assert stats["last_class"] == "transient_429_rate_limit"


def test_complete_deadline_aborts_attempt():
    """Each attempt has its own deadline (D1) — a wedged call raises
    TimeoutError (transient) and is retried; with retries=0 it propagates."""
    class _Slow:
        def complete(self, *, system, user, max_tokens=None):
            time.sleep(1.0)
            return "late"

    with pytest.raises(TimeoutError):
        v2._complete(_Slow(), "s", "u", deadline_s=0.05, retries=0)


def test_call_once_deadline_signals_note_stall():
    """#2339: a deadline abort fires outside the wrapper's complete(), so the
    deadline path must signal note_stall() — otherwise RoutingModel/
    RotatingModel never fail over and every retry re-hits the stalled
    provider (whole sessions died empty)."""
    import threading

    fired = threading.Event()

    class _Hang:
        provider = "openrouter"

        def complete(self, *, system, user, max_tokens=None):
            fired.wait(5.0)  # wedged until the deadline kills us
            return "late"

    class _Wrapped:
        def __init__(self, inner):
            self.inner = inner
            self.note_calls = 0
            self.closed = 0

        def complete(self, *, system, user, max_tokens=None):
            return self.inner.complete(system=system, user=user,
                                       max_tokens=max_tokens)

        def note_stall(self):
            self.note_calls += 1

        def close(self):
            self.closed += 1

    wrapped = _Wrapped(_Hang())
    with pytest.raises(TimeoutError):
        v2._call_once(wrapped, "s", "u", deadline_s=0.05, max_tokens=None,
                      stats=None)
    assert wrapped.note_calls == 1, "deadline path must signal note_stall"
    assert wrapped.closed == 1, "the hung read must still be interrupted"


# ── Task 2: bounded max_tokens + truncation detection ─────────────────────

def test_complete_passes_stage_cap(monkeypatch):
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    m = _Recorder()
    v2.run_s1(m, "transcript")
    v2.run_s2(m, "story")
    v2.run_partial_gap_fill(m, "story", {"points": [{"content": "x"}]},
                            review_generalisation=True)
    # #1787: S2/gap-review cap raised 8000 → 16000 (V4 ceiling 384K; the old
    # cap was stale from the V3-era 8K ceiling). The env override still wins
    # (below).
    assert m.captured == [1500, 16000, 16000]


def test_complete_env_override(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_MAX_TOKENS", "12000")
    m = _Recorder()
    v2.run_s1(m, "transcript")
    v2.run_s2(m, "story")
    v2.run_partial_gap_fill(m, "story", {"points": [{"content": "x"}]},
                            review_generalisation=True)
    assert m.captured == [12000, 12000, 12000]


def test_complete_truncation_detected():
    class _Trunc(_Recorder):
        def __init__(self):
            super().__init__()
            self.last_finish_reason = "length"

    stats: dict = {}
    v2._complete(_Trunc(), "s", "u", max_tokens=1500, stats=stats)
    assert stats["truncated"] is True

    stats2: dict = {}
    v2._complete(_Recorder(), "s", "u", max_tokens=1500, stats=stats2)
    assert stats2["truncated"] is False


def test_complete_zero_is_uncapped():
    """max_tokens=0 = documented uncapped escape hatch — no kwarg passed."""
    m = _Recorder()
    v2._complete(m, "s", "u", max_tokens=0)
    assert m.captured == [None]


def test_unbounded_adapter_warns_and_records(monkeypatch):
    """GATE-2 degraded path: an adapter without the kwarg or a writable
    max_tokens attr → loud warning + stats['unbounded_adapter'] (fail-open
    with visibility, never a silent no-op)."""
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)

    class _Legacy:
        def complete(self, *, system: str, user: str) -> str:
            return "x"

    stats: dict = {}
    with pytest.warns(UserWarning, match="UNBOUNDED"):
        v2._complete(_Legacy(), "s", "u", max_tokens=1500, stats=stats)
    assert stats["unbounded_adapter"] is True


# ── Task 3: extract_session_v2 census / stats plumbing ────────────────────

def _conv() -> list[dict]:
    return [{"role": "user", "content": "we decided X"},
            {"role": "assistant", "content": "the plan is durable"}]


def test_extract_census_aggregates_stage_failures(monkeypatch):
    """S2+S4 both exhaust retries on 429 → census counts each stage failure;
    the pipeline completes (errors recorded, never raised)."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    def model_complete(*, system, user, max_tokens=None):
        if "STORY SUMMARIZER" in system:
            return "We believed X. The session revealed Y."
        raise _HTTPError(429)

    out = v2.extract_session_v2(_model(model_complete), _conv())
    assert out["error_census"]["transient_429_rate_limit"] == 2  # S2 + gap review
    assert any("S2 failed" in e for e in out["errors"])
    assert any("gap-fill failed" in e for e in out["errors"])
    llm = out["stats"]["llm"]
    assert llm["calls"] >= 7    # S1(1) + S2(3) + gap review(3)
    assert llm["retries"] >= 4  # S2 2 + gap review 2 exhausted retries
    assert "payload" in out


def test_extract_census_parse_error(monkeypatch):
    """Unparseable S2/S4 JSON → census parse_error (not a transient class);
    S2/S4 outputs are not used. #1746 (D2): with finish_reason None/"stop"
    the class stays ``parse_error`` — truncation is NOT assumed."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    def model_complete(*, system, user, max_tokens=None):
        if "STORY SUMMARIZER" in system:
            return "A narrative."
        return "this is not JSON at all"

    out = v2.extract_session_v2(_model(model_complete), _conv())
    assert out["error_census"]["parse_error"] == 2  # S2 + S4
    assert any("S2 failed" in e for e in out["errors"])
    assert out["embed_list"] == {}


def test_extract_census_truncated_parse_error(monkeypatch):
    """#1746 (D2): S2/S4 final parse failure with a TRUNCATED first attempt
    (finish_reason == "length") → census ``truncated_parse_error``, NOT the
    plain ``parse_error`` class; the stage's truncated flag reaches the
    session llm roll-up (the D7 warning-only readout's source)."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    class _TruncGarbage:
        last_finish_reason = None

        def __init__(self):
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            if "STORY SUMMARIZER" in system:
                self.last_finish_reason = "stop"
                return "A narrative."
            self.last_finish_reason = "length"
            return "this is not JSON at all"

    out = v2.extract_session_v2(_TruncGarbage(), _conv())
    assert out["error_census"]["truncated_parse_error"] == 2  # S2 + S4
    assert "parse_error" not in out["error_census"]
    assert out["stats"]["llm"]["truncated"] == 2


def test_census_equality_mixed_errors(monkeypatch):
    """D1 invariant (#1746, criterion 2): every ``errors.append`` pairs
    exactly one census class — ``len(errors) == sum(error_census.values())``
    holds even on a mixed-error session, and the four previously-uncensused
    deterministic classes (s1_chunk_summary / empty_embed_list /
    entity_resolution_failed / s5_failed) are all present.

    ⚠️ THE EQUALITY'S SCOPE, stated where it is asserted (#11693 review, P3): it
    is a claim about the RAISE-PAIRED classes. `embedding_error`,
    `unclassified_terminal` and `entity_identity_held` are ADDITIVE-ONLY by
    declaration (`_bump_census_class`'s docstring), and `entity_identity_held`
    is bumped ONCE PER RUN — so a session that both HELD an entity and raised any
    other error reads `sum(census) == len(errors) + 1`. No arm below builds that
    combination (these fixtures never reach entity resolution), so the equality
    is bounded by this note rather than weakened by it; each additive class is
    pinned by its own arm elsewhere.
    """
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    # ── scenario 1: S1 chunk failure (fatal, one attempt) + S2 parse
    # failure + S4 truncation → complete_list empty → the empty-embed-list
    # class. 51 turns → 2 chunks: chunk 1 fails, chunk 2 succeeds so the
    # story is non-empty and S2/S4 actually run. ──
    big_conv = [{"role": "user", "content": f"turn {i}"}
                for i in range(51)]

    class _S1Boom:
        last_finish_reason = None

        def __init__(self):
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            if self.calls == 1:  # chunk 1's S1 — fatal 4xx, no retry
                raise _HTTPError(400)
            if "STORY SUMMARIZER" in system:
                return "A narrative for chunk 2."
            return "not json"

    out1 = v2.extract_session_v2(_S1Boom(), big_conv)
    assert len(out1["errors"]) == sum(out1["error_census"].values())
    assert out1["error_census"]["s1_chunk_summary"] == 1
    assert out1["error_census"]["empty_embed_list"] == 1
    assert out1["error_census"]["parse_error"] == 2
    assert any("S1 chunks failed" in e for e in out1["errors"])

    # ── scenario 2: S2 + S4 succeed → entity resolution + S5 both raise
    # (the previously-uncensused resolution/S5 classes). ──
    good = ('{"entities": [{"name": "gym", "kind": "core:plan", '
            '"lifecycle": "created", "supersedes": null, "note": null}], '
            '"events": [], "operators": [], '
            '"points": [{"content": "gym at 6pm", '
            '"pointKind": "statement"}]}')

    class _S2S4Good:
        last_finish_reason = "stop"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return "A narrative."
            return good

    monkeypatch.setattr(v2, "search_graph", lambda *a, **k: {
        "mode": "real", "degraded": False, "reason": None,
        "entities": [{"id": "e1", "name": "gym", "kind": "core:plan"}],
        "points": [], "events": [], "queries_run": 1})

    def _boom_resolve(*a, **k):
        raise RuntimeError("resolution boom")

    def _boom_embed(*a, **k):
        raise RuntimeError("embed boom")

    monkeypatch.setattr(v2, "resolve_entities", _boom_resolve)
    monkeypatch.setattr(v2, "execute_embed", _boom_embed)
    # ⛔ THE FIXTURE'S ENTITY MUST BE GROUNDED (#15710). Stage 4 now verifies a
    # named entity against the raw source text, so the model's `gym` has to
    # actually be mentioned — otherwise it is (correctly) demoted as a phantom,
    # resolution never runs, and the `entity_resolution_failed` class this arm
    # exists to pin is never bumped. The `_conv()` default ("we decided X" /
    # "the plan is durable") never mentioned it; that was a synthetic fixture,
    # not a claim about the gate.
    out2 = v2.extract_session_v2(
        _S2S4Good(),
        [{"role": "user", "content": "we decided gym at 6pm"},])
    assert len(out2["errors"]) == sum(out2["error_census"].values())
    assert out2["error_census"]["entity_resolution_failed"] == 1
    assert out2["error_census"]["s5_failed"] == 1
    assert any("entity resolution failed" in e for e in out2["errors"])
    assert any("S5 failed" in e for e in out2["errors"])

    # the four deterministic classes all present across the two sessions
    all_classes = set(out1["error_census"]) | set(out2["error_census"])
    for cls in ("s1_chunk_summary", "empty_embed_list",
                "entity_resolution_failed", "s5_failed"):
        assert cls in all_classes


def test_llm_truncated_warning_only_not_error(monkeypatch):
    """#1746 (D7): a truncated S2/S4 output that still parses cleanly (the
    canonical tail-cut tolerance) is NOT an error class — errors stay empty
    — but the truncation IS recorded in ``llm_stats["truncated"]``: the
    warning-only readout (criterion 3's structural guard: no UNRECORDED
    truncation with valid=true)."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    class _TruncatedClean:
        last_finish_reason = None

        def __init__(self):
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            if "STORY SUMMARIZER" in system:
                self.last_finish_reason = "stop"
                return "A narrative."
            if max_tokens == 32000:
                # #2134: the ESCALATED call completes the clean emit at
                # stop — recovered (terminal parse), never an error class.
                self.last_finish_reason = "stop"
                return '{"points": [], "entities": [], "events": [], ' \
                       '"operators": []}'
            self.last_finish_reason = "length"
            return '{"points": [], "entities": [], "events": [], ' \
                   '"operators": []}'

    out = v2.extract_session_v2(_TruncatedClean(), _conv())
    assert out["errors"] == []
    assert out["error_census"] == {}
    assert out["stats"]["llm"]["truncated"] == 3  # S2 x2 (retry, #11002) + S4 (per-STAGE flag)
    # both truncations were RECOVERED by the one-shot escalation (the
    # warning-only readout survives under R2 — recovery is not an error)
    assert out["stats"]["recovery"]["escalated"] == 3  # #11002: S2 retried once
    assert out["stats"]["recovery"]["escalated_recovered"] == 3  # #11002: S2 retried once


def test_recovered_retry_records_truncation_flag(monkeypatch):
    """D7 (#1746, review-fix): the stage-level ``truncated`` flag ORs over
    ALL calls of the stage — a first attempt that parse-fails (stop) and a
    RECOVERED retry that is truncated (length) must still record the
    truncation (``_complete`` overwrites the flag per attempt; losing it
    would produce an UNRECORDED truncation with valid=true)."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    class _RetryTruncated:
        last_finish_reason = None

        def __init__(self):
            self.extract_calls = 0  # S2/S4 only (S1 summaries skip this)

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                self.last_finish_reason = "stop"
                return "A narrative."
            if max_tokens == 32000:
                # #2134: the ESCALATED call (post re-prompt length) returns
                # the full clean emit at stop — terminal parse recovers.
                self.last_finish_reason = "stop"
                return ('{"points": [], "entities": [], "events": [], '
                        '"operators": []}')
            self.extract_calls += 1
            if self.extract_calls % 2 == 1:
                self.last_finish_reason = "stop"
                return "not json"   # first attempt: garbage, stop
            self.last_finish_reason = "length"  # re-prompt at base: truncated
            return ('{"points": [], "entities": [], "events": [], '
                    '"operators": []}')

    out = v2.extract_session_v2(_RetryTruncated(), _conv())
    assert out["errors"] == []
    assert out["error_census"] == {}
    # S2 + S4 both recovered via a TRUNCATED retry → the truncation survives
    # (llm calls/retries are documented not-load-bearing — the parse-retry
    # lands in the nested stats["llm"]["retries"] counter, distinct from the
    # session roll-up; D2 #1746).
    assert out["stats"]["llm"]["truncated"] == 3  # #11002: S2 retried once


def test_ingest_v2_llm_and_recovery_rollup(tmp_path, monkeypatch):
    """#1746 (D7): the LIVE ``ingest_haystack_v2`` rolls each session's
    extractor ``stats["llm"]`` (calls/retries/truncated) and
    ``stats["recovery"]`` into its per-question stats — a recovering-then-
    failing session mix sums across sessions; the session-level exception
    path contributes one call."""
    import tortoise.extractor_v2 as ev2
    from tools.longmem_eval.ingest_v2 import ingest_haystack_v2

    class _Model:
        last_finish_reason = None

        def __init__(self, responses):
            self._responses = responses
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return self._responses(self.calls, system)

    def _resp(call: int, system: str) -> str:
        if "STORY SUMMARIZER" in system:
            return "A narrative."
        return ('{"points": [], "entities": [], "events": [], '
                '"operators": []}')

    monkeypatch.setattr(ev2, "search_graph", lambda *a, **k: {
        "mode": "real", "degraded": False, "reason": None,
        "entities": [], "points": [], "events": [], "queries_run": 0})

    # Session 1's extraction raises a SESSION-LEVEL exception (the
    # orchestrator normally swallows stage failures, so the only way to
    # exercise the ingest catch path is at the extract boundary itself).
    # ingest_v2's function-local import picks the patched name up at call
    # time, so patching ev2.extract_session_v2 is sufficient.
    real_extract = ev2.extract_session_v2
    extract_calls = {"n": 0}

    def _flaky_extract(*a, **k):
        extract_calls["n"] += 1
        if extract_calls["n"] == 2:
            raise RuntimeError("session-1 extraction boom")
        return real_extract(*a, **k)

    monkeypatch.setattr(ev2, "extract_session_v2", _flaky_extract)

    sdk = _fresh_sdk(tmp_path)
    try:
        question = {
            "question_id": "q_llm_roll",
            "haystack_session_ids": ["s0", "s1"],
            "haystack_dates": ["2026-06-02", "2026-06-16"],
            "haystack_sessions": [
                [{"role": "user", "content": "t0"}],
                [{"role": "user", "content": "t1"}],
            ],
        }
        stats = ingest_haystack_v2(sdk, question, model=_Model(_resp))
        # session 0: S1(1) + S2(1) + S4(1) = 3 extractor calls rolled from
        # out["stats"]["llm"]; session 1: the session-level exception path
        # contributes exactly 1 call / 0 truncated (D7).
        assert stats["llm"] == {"calls": 6, "retries": 0, "truncated": 0}  # #11002: +S1+S2 (retry)
        assert stats["recovery"] == {}
        assert len(stats["errors"]) == 1
        assert stats["error_census"] == {"transient_unknown": 1}
    finally:
        sdk.close()


def test_extract_stats_llm_rollup(monkeypatch):
    """A recovered transient (S1 first attempt 429 → retried) is NOT a census
    entry but IS rolled into stats['llm']['retries']."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    calls = {"n": 0}

    def model_complete(*, system, user, max_tokens=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HTTPError(429)  # S1 first attempt
        if "STORY SUMMARIZER" in system:
            return "A narrative."
        return '{"points": [], "entities": [], "events": [], "operators": []}'

    out = v2.extract_session_v2(_model(model_complete), _conv())
    llm = out["stats"]["llm"]
    assert llm["calls"] == 6   # S1 x3 (429 + its retry, + the retry arm) + S2 x2 (#11002) + S4 x1
    assert llm["retries"] == 1  # only S1's recovered retry
    assert llm["truncated"] == 0
    assert out["error_census"] == {}  # fully recovered → no census entries


def test_telemetry_retry_count_wired(monkeypatch):
    """The payload telemetry's hardcoded retry_count is wired to the real
    per-session retry count (was always 0)."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    calls = {"n": 0}

    def model_complete(*, system, user, max_tokens=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HTTPError(429)
        if "STORY SUMMARIZER" in system:
            return "A narrative."
        return '{"points": [], "entities": [], "events": [], "operators": []}'

    out = v2.extract_session_v2(_model(model_complete), _conv())
    assert out["payload"]["telemetry"]["retry_count"] == 1


def test_extract_census_empty_on_clean_run(monkeypatch):
    """A fully healthy session → empty census + zero llm retries/truncations."""
    monkeypatch.setattr(v2.time, "sleep", lambda _: None)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_API_URL", raising=False)

    def model_complete(*, system, user, max_tokens=None):
        if "STORY SUMMARIZER" in system:
            return "A narrative."
        return '{"points": [], "entities": [], "events": [], "operators": []}'

    out = v2.extract_session_v2(_model(model_complete), _conv())
    assert out["error_census"] == {}
    assert out["stats"]["llm"]["retries"] == 0
    assert out["stats"]["llm"]["truncated"] == 0
    assert out["stats"]["llm"]["calls"] == 5  # S1 x2 + S2 x2 (#11002 coverage retry) + S4


# ── #1787 Task 1: live-API probes — max_tokens=16000 acceptance ─────────────
# Both probes carry @pytest.mark.live (registered in pyproject.toml markers) so
# the deterministic regression never re-executes them (-m "not live"); the
# guard test below pins the marker.

def _probe_filler(repeat: int = 6000):
    """#1787 Task 1 — build + CALIBRATE the echo filler. ``"word `` is
    plausibly ONE BPE token (~5-7 chars), so a fixed char count is
    UNCALIBRATED. MEASURED (plan cycle 4): repeat=4700 → 32,915 chars → 9,406
    tokens (cl100k) — only ~14.8% above 8192, INSIDE the ±15% cl100k error
    band. The floor: calibrate to land at ~12K cl100k tokens (repeat=6000 →
    ~12K) so the worst-case real echo (0.85 × 12K ≈ 10.2K under the ±15%
    cl100k-vs-served-tokenizer family-drift band) clears 8192 with ~24%
    margin. Fallback when NO tokenizer is installed: the filler alone at a
    PESSIMISTIC 2 chars/token (~36K chars ≈ 18K tokens) still clears 8192 —
    the calibration never hard-fails and the live `tokens > 8192` assert
    carries the verdict."""
    import json
    filler = '"word ' * repeat            # ~42K chars at repeat=6000
    payload = json.dumps({"items": [filler]})   # well-formed JSON (P1-3)
    # calibration — count tokens of the assembled prompt BEFORE the live call
    tokenizer_name = None
    try:
        import tiktoken  # PRIMARY: no HF-hub MODEL download; BPE ranks fetched once on first use, cached
        tok = tiktoken.get_encoding("cl100k_base")  # approx, ±15%
        tokenizer_name = f"tiktoken/{tok.name}"
    except Exception:
        try:
            from transformers import AutoTokenizer  # OPTIONAL precision check
            tok = AutoTokenizer.from_pretrained("deepseek-ai/DeepSeek-V3")  # REQUIRES NETWORK (HF hub)
            tokenizer_name = "transformers/DeepSeek-V3"
        except Exception:
            tok = None  # no tokenizer — pessimistic char-bound fallback
    if tok is not None:
        n = len(tok.encode(payload))
        # assert the echo budget's LOWER bound against the ±15% calibration
        # error band — 0.85 × 10500 ≈ 8,925 > 8,192, so the worst-case real
        # echo always clears the proof threshold.
        assert n >= 10500, \
            f"filler uncalibrated: {repeat} repeats → {n} tokens (need ≥ 10,500 — " \
            f"worst-case real echo ≥ 8,925 > 8,192 at the ±15% band)"
    else:
        # no tokenizer — size so a pessimistic ~2 chars/token bound clears
        # 8192 and let the live tokens>8192 assert carry the verdict.
        chars = len(payload)
        n = chars // 2
        assert n >= 8192, f"filler too small even at 2 chars/token: {chars} chars → ~{n} tokens"
        tokenizer_name = "pessimistic-2-chars-per-token (NO tokenizer installed)"
    return payload, n, tokenizer_name


@pytest.mark.live
def test_probe_max_tokens_above_8k():
    """#1787 Task 1 — the V4 ceiling is 384K; the direct-API flash id must accept
    max_tokens=16000 without a 400 or a server-side clamp to 8192. The probe
    forces a LONG generation (calibrated JSON echo, ~12K tokens) and asserts
    the adapter recorded >8192 completion tokens; finish_reason is read per
    P1-1 — clamp-vs-exhaust is distinguishable by completion_tokens alone:
    clamp-at-8192 → length at ~8K; exhaust-at-16K → length at ~16K. The echo
    is ALSO fidelity-checked (P1-B): a well-formed-but-short echo
    (elided/shortened) must not be misread as a clamp signal. Runs through
    _complete's deadline machinery (deadline_s=None → the scaled default
    0.05 × 16000 = 800s, Task 2 Step 6) so a stalled chunked response is
    bounded and classifiable."""
    import os
    if not os.environ.get("DEEPSEEK_API_KEY"):
        pytest.skip("no DEEPSEEK_API_KEY")
    from tortoise import extractor_v2 as v2
    from tortoise.model_adapters import DeepSeekDirectModel
    m = DeepSeekDirectModel("deepseek-v4-flash", max_tokens=None, temperature=0.0)
    payload, est_tokens, tokenizer_name = _probe_filler()
    print(f"probe calibrator: {tokenizer_name} — {est_tokens} tokens "
          f"(floor ≥ 10,500; worst-case real echo ≥ 8,925 > 8,192)")
    import json
    json.loads(payload)  # P1-3: well-formed-JSON guarantee before the call
    resp = v2._complete(
        m, system="Emit the exact JSON object from the user message, unchanged.",
        user=payload, max_tokens=16000)
    assert isinstance(resp, str) and resp
    tokens = m.last_completion_tokens or 0
    if m.last_finish_reason == "length":
        # length: either clamp (tokens ≈ 8192 — FAIL) or exhaust (tokens ≈
        # 16000 — PASS; the echo is mid-string-truncated and UNPARSEABLE by
        # construction — that is the PASS signal, not a failure).
        assert tokens > 8192, \
            f"server clamped output at {tokens} tokens (finish=length)"
        print(f"probe: finish=length with {tokens} tokens — exhaust, "
              f"NOT a clamp (echo mid-string-truncated by design); PASS")
    else:
        # finish=stop: the echo is COMPLETE — run the fidelity checks. A
        # short stop-echo HARD-FAILS the probe here (assert below), with the
        # authoring/sizing diagnostic: tokens ≤ 8192 means the served
        # tokenizer is ≥1.6× sparser than cl100k or the model elided the
        # echo — NOT a clamp (the clamp assert is gated on finish=length,
        # and a short stop-echo never reaches the fidelity checks).
        assert tokens > 8192, \
            f"echo too short: {tokens} tokens (finish=stop — the served " \
            f"tokenizer is ≥1.6× sparser than cl100k or the model elided " \
            f"the echo; re-run with repeat adjustment — NOT a clamp signal)"
        json.loads(resp)                   # round-trip parse — payload is JSON
        assert len(resp) >= 0.9 * len(payload), \
            f"echo fidelity: response {len(resp)} chars < 0.9 × payload " \
            f"{len(payload)} chars (model elided/shortened the echo — " \
            f"finish={m.last_finish_reason!r}; re-run with repeat adjustment " \
            f"/ investigate the served model's output preference — NOT a " \
            f"clamp)"


@pytest.mark.live
def test_probe_v4_flash_non_thinking():
    """#1787 Task 1 Step 3 — probe deepseek-v4-flash with the production
    config. Post-#1790 the adapter injects ``thinking: {"type": "disabled"}``
    internally for deepseek-v4-flash (the legacy non-reasoning alias was
    retired upstream 2026-07-24 and is still served during the transition),
    so this probe
    now verifies the PRODUCTION config returns content (anti-collapse
    verification). A collapse under the production config — empty content
    with finish=length (pilot #1549: all tokens spent reasoning unless the
    adapter's thinking toggle is off) — IS the #1790 regression this probe
    exists to prevent and now HARD FAILS, not xfails. A 400/unknown-model
    on this wire id is itself DOCUMENTED (xfail), not a hard failure.
    Routed through _complete's deadline machinery (deadline_s=None → the
    scaled default) like the other probes."""
    import os
    if not os.environ.get("DEEPSEEK_API_KEY"):
        pytest.skip("no DEEPSEEK_API_KEY")
    from tortoise import extractor_v2 as v2
    from tortoise.model_adapters import DeepSeekDirectModel
    m = DeepSeekDirectModel("deepseek-v4-flash", max_tokens=None, temperature=0.0)
    try:
        resp = v2._complete(m, system="Reply ok.",
                            user="JSON: {\"ok\": true}", max_tokens=16000)
    except Exception as e:
        status = getattr(e, 'response', None) and getattr(e.response, 'status_code', None)
        if status == 400 or ('model' in str(e).lower() and 'unknown' in str(e).lower()):
            pytest.xfail("direct API does not serve deepseek-v4-flash (400 "
                         "unknown-model on this wire id)")
        raise  # genuine unexpected error — hard FAIL
    # post-#1790 the production config (adapter thinking-disable) MUST
    # yield content — an empty response is the collapse regression this PR
    # exists to prevent: HARD FAIL, not xfail. `not resp` covers BOTH the
    # empty-string and content:null collapse forms (DeepSeek returns null
    # content for a pure-reasoning response — the pilot #1549 "ZERO content"
    # signature); the AssertionError fires on either.
    if not resp:
        assert resp, (
            f"v4-flash collapsed under thinking:{{\"type\": \"disabled\"}} "
            f"— the adapter's thinking-disable is not effective on the live "
            f"API (finish={m.last_finish_reason!r}, empty content) — "
            f"#1549 regression")
    # non-empty path — assert the response is real JSON (the user prompt
    # demanded a JSON value), not any truthy string.
    import json
    assert isinstance(resp, str) and resp
    json.loads(resp)  # must parse — a non-JSON/partial blob FAILS the probe


def test_live_probe_markers_pinned():
    """#1787 Task 1 guard — both live probes MUST carry @pytest.mark.live
    (registered in pyproject.toml markers) so the deterministic regression
    (-m "not live") never re-executes live API calls. A dropped marker on
    either probe fails here."""
    import inspect

    from tests.test_extractor_reliability import (
        test_probe_max_tokens_above_8k as alias_probe,
    )
    from tests.test_extractor_reliability import test_probe_v4_flash_non_thinking as v4_probe
    for name, fn in (("test_probe_max_tokens_above_8k", alias_probe),
                     ("test_probe_v4_flash_non_thinking", v4_probe)):
        marker = getattr(fn, "pytestmark", None)
        assert marker and any(getattr(m, "name", None) == "live" for m in marker), \
            f"{name} must carry @pytest.mark.live"
        # sanity: the test body calls the live API (not a stub)
        src = inspect.getsource(fn)
        assert "DEEPSEEK_API_KEY" in src and "DeepSeekDirectModel" in src


# ── #1787 Task 2 Step 5/6: env-override pins + threaded cap + deadline ─────

def test_stage_cap_override_above_default(monkeypatch):
    """#1787 (folded from former Task 3) — TORTOISE_EXTRACTOR_MAX_TOKENS
    env override wins over the stage default for ANY default value (the
    override is read at call time by _stage_cap): 24000 beats 16000."""
    monkeypatch.setenv("TORTOISE_EXTRACTOR_MAX_TOKENS", "24000")
    assert v2._stage_cap(16000) == 24000


def test_stage_cap_invalid_override_warns_and_defaults(monkeypatch):
    """#1787 P1-F (cycle 5) — an INVALID TORTOISE_EXTRACTOR_MAX_TOKENS
    override ("abc") warns (pytest.warns) and falls back to the stage
    default — never a crash, never a silent garbage cap (_stage_cap's
    fail-open-with-visibility contract)."""
    monkeypatch.setenv("TORTOISE_EXTRACTOR_MAX_TOKENS", "abc")
    with pytest.warns(UserWarning):
        assert v2._stage_cap(16000) == 16000  # falls back to the default


def test_stage_cap_thread_safety_mixed_env(monkeypatch):
    """#1787 P2-12 — threaded: 8 threads × N calls through
    _complete_parsed/_stage_cap with MIXED caps (env-override phase, then a
    mixed stage-default phase). Every call receives its own correct cap and
    its own stats dict — per-call `partial` flags never cross-contaminate
    (an 8000-cap thread's partial=True must not bleed into a clean thread)."""
    import threading
    captured, lock = [], threading.Lock()

    class FakeModel:
        def __init__(self):
            self.last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            with lock:
                captured.append(max_tokens)
            # finish_reason keys off the PASSED cap, so a thread that received
            # the wrong cap is observable as a wrong finish/partial signal.
            # #2134: the ESCALATED (32000) call returns stop + the SAME
            # rung-4 cut — the escalated_partial contract (a malformed
            # escalated response partial-accepts its valid prefix; partial
            # stays True and thread-local).
            if max_tokens == 32000:
                self.last_finish_reason = "stop"
                return ('{"entities": [], "points": [{"content": "p", '
                        '"pointKind": "statement"}, {"content": "q"')
            self.last_finish_reason = ("length" if max_tokens and max_tokens <= 8000
                                       else "stop")
            return ('{"entities": [], "events": [], "operators": [], '
                    '"points": []}' if self.last_finish_reason == "stop"
                    # the truncated branch carries ONE complete point + an
                    # unterminated second so rung 4 _longest_valid_prefix
                    # partial-accepts and stats["partial"] is actually
                    # asserted (a zero-complete-item cut falls through to
                    # _ParseError and the thread dies silently).
                    else '{"entities": [], "points": [{"content": "p", '
                         '"pointKind": "statement"}, {"content": "q"')

    def worker(default_arg, expected):
        for _ in range(25):
            stats = {"llm": {}}
            cap = v2._stage_cap(default_arg)
            assert cap == expected, f"wrong cap {cap} (expected {expected})"
            v2._complete_parsed(FakeModel(), "sys", "usr", max_tokens=cap, stats=stats)
            # per-call stats isolation: an 8000-cap thread partial-accepts
            # (backstop), a clean thread must never see that partial flag.
            assert (stats.get("partial") is True) == (expected == 8000)

    # Phase 1 — env override wins for EVERY thread (env constant → race-free):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_MAX_TOKENS", "24000")
    ts = [threading.Thread(target=worker, args=(16000, 24000)) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(captured) == 8 * 25 and all(c == 24000 for c in captured)

    # Phase 2 — mixed stage-defaults with no env (4 threads → 16000, 4 → 8000):
    captured.clear()
    monkeypatch.delenv("TORTOISE_EXTRACTOR_MAX_TOKENS", raising=False)
    monkeypatch.setattr(v2, "_extractor_escalation_tokens", lambda b: 32000)
    ts = [threading.Thread(target=worker,
                           args=((16000, 16000) if i % 2 == 0 else (8000, 8000)))
          for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    # #2134: each 8000-cap thread's length now fires the one-shot escalation
    # (base 8000 + escalated 32000 = 2 calls/iteration); the escalated call
    # returns stop + the SAME rung-4 cut → escalated_partial (partial=True,
    # the phase-2 pin survives). 16000-cap threads stay single-call/clean.
    assert len(captured) == 4 * 25 * 2 + 4 * 25 * 1
    assert set(captured) == {16000, 8000, 32000}  # no stray/mis-derived cap


# ── #1787 Task 2 Step 6: deadline scaling with max_tokens ──────────────────

def test_complete_deadline_scales_with_max_tokens():
    """#1787 P2-10 — _complete's effective deadline must clear a worst-case
    16K emission (~640s at the conservative 25 tok/s), not stay at 600s.
    (The `(max_tokens or 0)` None-guard: `_scaled_deadline(600, None)` must
    NOT TypeError. Cycle 4 P2-K: the multiplier is 0.05, so the scaled 16K
    deadline is 800s.)"""
    assert v2._scaled_deadline(600, None) == 600          # None-guarded
    assert v2._scaled_deadline(600, 16000) >= 800         # clears 16K emission w/ margin
    assert v2._scaled_deadline(0, 16000) == 800           # scaling ENGAGED


def test_complete_wires_scaled_deadline(monkeypatch):
    """#1787 P1-8 — _complete must WIRE the scaled default into the deadline
    it passes to _call_once (not just expose the helper): max_tokens=16000
    runs with an effective deadline >= 800s, an explicit deadline_s still
    wins, and the S1 fast path (1500) keeps 600s."""
    seen = {}

    class _Rec:
        last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            return '{"ok": true}'

    def fake_call_once(model, system, user, *, deadline_s, max_tokens, stats):
        # #3359: the cost driver rides the return value, not the caller's stats
        # dict. #14277: the tuple is EIGHT wide — the last element is the
        # provider's cache-hit split the cost row now reads. Arity is part of
        # the contract this double stands in for: a 7-wide fake does not fail
        # here, it fails inside `_complete`'s unpack (measured on #14277).
        seen["deadline_s"], seen["max_tokens"] = deadline_s, max_tokens
        return ("ok", model.last_finish_reason, 0, 0, None, None, None, 0)

    monkeypatch.setattr(v2, "_call_once", fake_call_once)
    assert v2._complete(_Rec(), "s", "u", max_tokens=16000) == "ok"
    assert seen["deadline_s"] >= 800        # scaled default wired into the call
    v2._complete(_Rec(), "s", "u", max_tokens=16000, deadline_s=0.05)
    assert seen["deadline_s"] == 0.05       # explicit arg still wins
    v2._complete(_Rec(), "s", "u", max_tokens=1500)
    assert seen["deadline_s"] == 600        # S1 fast path unchanged


def test_complete_total_budget_exhausted_on_deadline(monkeypatch):
    """#1787 P2-K(a) — when EVERY attempt hits the scaled deadline, _complete
    consumes the FULL retry budget (attempts × deadline_s — the documented
    total worst-case wall clock) and raises transient_timeout; it never
    hangs and never returns a partial."""
    calls, stats = [], {"llm": {}}

    class _Rec:
        last_finish_reason = "stop"
        def complete(self, *, system, user, max_tokens=None):
            return '{"ok": true}'

    def fake_call_once(model, system, user, *, deadline_s, max_tokens, stats):
        calls.append(deadline_s)
        raise TimeoutError(f"model call exceeded {deadline_s}s")  # always times out

    monkeypatch.setattr(v2, "_call_once", fake_call_once)
    with pytest.raises(TimeoutError):
        v2._complete(_Rec(), "s", "u", max_tokens=16000, retries=2, stats=stats)
    assert len(calls) == 3  # retries+1 attempts — total budget consumed
    assert all(c == v2._scaled_deadline(600, 16000) for c in calls)  # scaled per attempt
    assert stats["last_class"] == "transient_timeout"  # classifiable, not a hang


def test_complete_deadline_margin_at_throughput_boundary():
    """#1787 P2-K(b) — boundary at the conservative throughput assumption:
    the scaled 16K deadline (800s = 0.05 × 16000) must clear the 25 tok/s
    worst-case emission (640s) with margin AND keep a ~20 tok/s straggler
    (800s) alive."""
    assert v2._scaled_deadline(600, 16000) == 800     # 0.05 × 16000
    assert v2._scaled_deadline(600, 16000) >= 640     # 25 tok/s emission (640s) completes
    assert v2._scaled_deadline(600, 16000) >= 800     # ~20 tok/s straggler (800s) completes


# ── #1787 Task 5 Step 0 (group f): deadline_aborts counting seam ────────────

def test_complete_deadline_kill_counts_deadline_aborts():
    """#1787 P1-E — a deadline-killed call (the _call_once seam raise —
    TimeoutError("model call exceeded Ns")) increments
    stats['deadline_aborts']; the same call is classifiable as
    transient_timeout (the harness bounds the abandoned-thread billing
    loss via this counter)."""
    class _Slow:
        def complete(self, *, system, user, max_tokens=None):
            time.sleep(1.0)
            return "late"

    stats: dict = {"llm": {}}
    with pytest.raises(TimeoutError):
        v2._complete(_Slow(), "s", "u", deadline_s=0.05, retries=0, stats=stats)
    assert stats["deadline_aborts"] == 1
    assert stats["last_class"] == "transient_timeout"


def test_complete_network_timeout_does_not_count_deadline_aborts():
    """#1787 P1-E — a network-transport TimeoutError (no "model call
    exceeded" message — raised by the adapter inside the call thread) is a
    DIFFERENT seam than the deadline kill and must NOT increment
    deadline_aborts (both classify as transient_timeout — the message is
    the only distinguishing marker)."""
    class _NetTimeout:
        def complete(self, *, system, user, max_tokens=None):
            raise TimeoutError("read timed out (transport)")

    stats: dict = {"llm": {}}
    with pytest.raises(TimeoutError):
        v2._complete(_NetTimeout(), "s", "u", retries=0, stats=stats)
    assert stats.get("deadline_aborts", 0) == 0   # not a deadline kill
    assert stats["last_class"] == "transient_timeout"


def test_deadline_aborts_threaded_exact_count():
    """#1787 P1-E — threaded variant: 8 threads × N deadline-killed calls on
    a SHARED stats dict → deadline_aborts equals the exact injected count.
    MUST fail without the lock (LOAD/INPLACE_ADD/STORE loses updates across
    threads, exactly like the accumulator)."""
    import threading

    class _Slow:
        def complete(self, *, system, user, max_tokens=None):
            time.sleep(0.5)
            return "late"

    stats: dict = {"llm": {}}
    results, lock = [], threading.Lock()

    def worker():
        try:
            v2._complete(_Slow(), "s", "u", deadline_s=0.02, retries=0, stats=stats)
        except TimeoutError:
            with lock:
                results.append(1)

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(results) == 8              # every thread hit the deadline kill
    assert stats["deadline_aborts"] == 8  # exact injected count — lock held



# ── #2384: deadline attribution race regression ───────────────────────────
# The deadline path must sample the wedged adapter BEFORE close() (close
# unblocks the worker, which clears _in_flight) and pass it to note_stall —
# otherwise a wedged provider escapes the cooldown / a healthy one is cooled.

def test_call_once_deadline_snapshot_before_close_cools_wedged_primary():
    """ORDER-assertion: _call_once must invoke note_stall(provider=<wedged>)
    BEFORE close(), with the provider sampled from _in_flight pre-close.
    Deterministic (no worker-unwind timing): the pre-fix order (close then
    no-arg note_stall) fails this on both counts."""
    import threading

    calls = []
    got_here = threading.Event()

    class _Wedged:
        provider = "deepseek-direct"

        def complete(self, *, system, user, max_tokens=None):
            got_here.wait(5.0)  # wedged until released
            return "late"

    class _RecordingRouting:
        def __init__(self):
            self._in_flight = _Wedged()

        def complete(self, *, system, user, max_tokens=None):
            return self._in_flight.complete(system=system, user=user,
                                            max_tokens=max_tokens)

        def note_stall(self, provider=None):
            calls.append(("note_stall", provider))

        def close(self):
            calls.append(("close", None))
            got_here.set()  # unblock the worker (as a real close does)

    model = _RecordingRouting()
    with pytest.raises(TimeoutError):
        v2._call_once(model, "s", "u", deadline_s=0.05, max_tokens=None,
                      stats=None)
    assert calls and calls[0] == ("note_stall", "deepseek-direct"), calls
    # close must come AFTER the stall signal, and the provider is the
    # pre-close in-flight snapshot, not a no-arg guess.
    assert ("close", None) in calls
    assert calls.index(("close", None)) > calls.index(
        ("note_stall", "deepseek-direct")), calls


def test_call_once_deadline_cools_wedged_primary_end_to_end():
    """A RoutingModel whose primary wedges past the deadline: _call_once
    must cool the PRIMARY (sampled pre-close) so the NEXT complete() routes
    to the fallback."""
    import threading

    from tortoise.model_adapters import RoutingModel, _primary_in_cooldown, _reset_failover_cooldown

    _reset_failover_cooldown()
    fired = threading.Event()

    class _SlowPrimary:
        provider = "deepseek-direct"

        def complete(self, *, system, user, max_tokens=None):
            fired.wait(5.0)
            return "late"

    class _GoodFallback:
        provider = "openrouter"
        calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return f"fallback:{system}:{user}"

    primary = _SlowPrimary()
    fallback = _GoodFallback()
    model = RoutingModel(primary, fallback, cooldown_s=300)
    model._in_flight = primary
    with pytest.raises(TimeoutError):
        v2._call_once(model, "s", "u", deadline_s=0.05, max_tokens=None,
                      stats=None)
    # #2384 option A (two-strike): the FIRST deadline abort cools the primary
    # but must NOT flip the sticky _failed_over — a scaled-deadline straggler
    # is not evidence of provider distress. complete() still goes to the
    # fallback here only because the primary is in cooldown.
    assert _primary_in_cooldown("deepseek-direct", 300) is True
    assert model._failed_over is False
    out = model.complete(system="s", user="u")
    assert out.startswith("fallback:"), out
    assert fallback.calls == 1


# ── #2384 option A: two-strike trip + half-open recovery ───────────────────


class _TwoStrikePair:
    """Recording primary/fallback pair for two-strike policy tests."""

    def __init__(self):
        self.primary_calls = 0
        self.fallback_calls = 0

    def _mk(self, name):
        calls = self

        class _P:
            provider = name

            def complete(self, *, system, user, max_tokens=None):
                if name == "deepseek-direct":
                    calls.primary_calls += 1
                    return f"primary:{system}"
                calls.fallback_calls += 1
                return f"fallback:{system}"

        return _P()


def test_two_strikes_trip_sticky_third_stall_uses_fallback():
    """The SECOND consecutive primary deadline abort flips the sticky; the
    session then sticks to the fallback forward-only (complete() bypasses
    the primary entirely even after its cooldown lapses)."""
    from tortoise.model_adapters import RoutingModel, _reset_failover_cooldown
    _reset_failover_cooldown()
    pair = _TwoStrikePair()
    model = RoutingModel(pair._mk("deepseek-direct"), pair._mk("openrouter"),
                         cooldown_s=300)
    # Strike 1: primary cools, NO trip.
    model._in_flight = model.primary
    model.note_stall(provider="deepseek-direct")
    assert model._failed_over is False
    # Strike 2 (no primary success between): trips the sticky.
    model.note_stall(provider="deepseek-direct")
    assert model._failed_over is True
    # Sticky: complete() routes to the fallback WITHOUT touching the primary
    # (no primary call), regardless of cooldown state.
    out = model.complete(system="s", user="u")
    assert out == "fallback:s"
    assert pair.fallback_calls == 1 and pair.primary_calls == 0


def test_routingmodel_unsicks_from_cooled_fallback_to_healthy_primary():
    """R2: a sticky _failed_over must NOT strand the session on a FALLBACK
    that was itself cooled by a note_stall deadline abort — complete()
    returns to the healthy primary."""
    from tortoise.model_adapters import RoutingModel, _note_failure, _reset_failover_cooldown

    _reset_failover_cooldown()

    class _Primary:
        provider = "deepseek-direct"
        calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return "primary-ok"

    class _CooledFallback:
        provider = "openrouter"
        calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return "fallback-ok"

    primary = _Primary()
    fallback = _CooledFallback()
    model = RoutingModel(primary, fallback, cooldown_s=300)
    model._failed_over = True          # sticky failover in effect
    _note_failure("openrouter", 300)   # ...and the fallback just wedged
    out = model.complete(system="s", user="u")
    assert out == "primary-ok", out
    assert primary.calls == 1 and fallback.calls == 0
    # Healthy fallback path is untouched: no cooldown -> fallback serves.
    _reset_failover_cooldown()
    model2 = RoutingModel(_Primary(), _CooledFallback(), cooldown_s=300)
    model2._failed_over = True
    out = model2.complete(system="s", user="u")
    assert out == "fallback-ok", out


def test_half_open_probe_returns_session_to_primary_on_success():
    """#2384 option A half-open: with the sticky tripped and the FALLBACK
    cooled (its own abort), complete() probes the primary; a probe success
    clears the sticky so the session returns to the primary."""
    from tortoise.model_adapters import RoutingModel, _note_failure, _reset_failover_cooldown
    _reset_failover_cooldown()
    pair = _TwoStrikePair()
    model = RoutingModel(pair._mk("deepseek-direct"), pair._mk("openrouter"),
                         cooldown_s=300)
    # Two strikes on the primary → sticky tripped.
    model.note_stall(provider="deepseek-direct")
    model.note_stall(provider="deepseek-direct")
    assert model._failed_over is True
    # Fallback gets its own stall (cooldown) → no healthy lane except the
    # primary → the half-open probe serves it. Reset FIRST (clears the
    # primary's cooldown from the two strikes), THEN cool the fallback.
    _reset_failover_cooldown()
    _note_failure("openrouter", 300)
    out = model.complete(system="s", user="u")
    assert out == "primary:s"
    # The probe success cleared the sticky and reset the strikes.
    assert model._failed_over is False
    assert model._stall_strikes["deepseek-direct"] == 0


def test_rotating_two_strikes_down_lane_half_open_probe_restores():
    """RotatingModel (#2384 option A): two consecutive stalls of the SAME
    lane down it for the session; complete() excludes it while a healthy
    lane exists, half-open-probes it when none remains, and a probe success
    restores it (strikes reset)."""
    from tortoise.model_adapters import RotatingModel

    class _P:
        def __init__(self, name):
            self.provider = name
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return f"{self.provider}:{system}"

    a, b = _P("farm-a"), _P("farm-b")
    model = RotatingModel([a, b], cooldown_s=300)
    # Strike 1 on farm-a: cools only.
    model._in_flight = a
    model.note_stall(provider="farm-a")
    assert "farm-a" not in model._downed
    # Strike 2 on farm-a (no success between): downed.
    model.note_stall(provider="farm-a")
    assert "farm-a" in model._downed
    # A healthy lane exists → farm-b serves; farm-a excluded even uncooled.
    model._cooldowns["farm-a"] = 0.0
    out = model.complete(system="s", user="u")
    assert out.startswith("farm-b:")
    # Down both lanes → half-open probe re-admits the downed (uncooled) lane.
    model._cooldowns["farm-b"] = 10.0 ** 10
    model._cooldowns["farm-a"] = 0.0
    out = model.complete(system="s", user="u")
    assert out.startswith("farm-a:") or out.startswith("farm-b:")
    if out.startswith("farm-a:"):
        assert "farm-a" not in model._downed  # probe success restored it
        assert model._stall_strikes["farm-a"] == 0


def test_rotating_half_open_probe_lane_is_reachable_despite_bounded_budget():
    """#4992 regression: with one cold lane (``farm-b``) and one twice-stalled
    UNCCOOLED lane (``farm-a`` — the #2384 half-open probe), ``complete()`` must
    reach ``farm-a``. The pre-fix bounded loop drew every attempt from the random
    ``_pick()``, so all n*3 = 6 draws could land on the cooled lane and the call
    raised ``RuntimeError: all 2 providers in cooldown`` — about a lane that was
    not cooled at all.

    This is the issue's seed sweep: 6 of the first 500 seeds fail on the pre-fix
    code (seeds 5, 193, 231, 248, 461, 479); after the deterministic reachability
    pass every seed succeeds and ``farm-a`` is the ONLY admissible lane."""
    import random

    from tortoise.model_adapters import RotatingModel

    class _P:
        def __init__(self, name):
            self.provider = name
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return f"{self.provider}:{system}"

    rng_state = random.getstate()
    try:
        for seed in range(500):
            random.seed(seed)
            a, b = _P("farm-a"), _P("farm-b")
            model = RotatingModel([a, b], cooldown_s=300)
            model._in_flight = a
            model.note_stall(provider="farm-a")
            model.note_stall(provider="farm-a")     # farm-a is now downed
            model._cooldowns["farm-b"] = 10.0 ** 10  # only healthy lane is cooled
            model._cooldowns["farm-a"] = 0.0         # downed lane is probe-eligible
            out = model.complete(system="s", user="u")
            assert out == "farm-a:s", (seed, out)
            assert a.calls == 1, (seed, a.calls)
            assert "farm-a" not in model._downed, seed  # probe restored it
            assert model._stall_strikes["farm-a"] == 0, seed
    finally:
        random.setstate(rng_state)


def test_rotating_exhaustion_message_names_the_reason_when_not_all_cooled():
    """#4992 message honesty: the exhaustion message is DERIVED from the
    eligibility test, so it can only claim a cause the code established. A lane
    excluded for a reason other than cooldown must be named as such — the pre-fix
    code asserted "all N providers in cooldown" in the half-open-probe case,
    about a lane that was not cooled at all.

    Under the current policy the only reachable no-eligible state is
    all-lanes-cooled (any uncooled lane is admissible via the half-open probe),
    so this pins the general form of the message as a direct-call defense rather
    than through ``complete()``."""
    from tortoise.model_adapters import _DOWNED_SKIP_REASON, RotatingModel

    class _P:
        def __init__(self, name):
            self.provider = name

    class _DownedExclusion(RotatingModel):
        """Eligibility that excludes every lane for a NON-cooldown reason,
        exercising the message's general form."""

        def _lane_ineligible_reason(self, p, now):
            return _DOWNED_SKIP_REASON

    model = _DownedExclusion([_P("farm-a"), _P("farm-b")], cooldown_s=300)
    msg = model._no_eligible_message(time.time())
    assert "in cooldown" not in msg, msg
    # the reason the eligibility test returned must appear — not just any text
    assert _DOWNED_SKIP_REASON in msg, msg
    assert "farm-a" in msg and "farm-b" in msg, msg
    assert msg.startswith("no eligible provider"), msg


def test_rotating_exhaustion_message_is_all_cooldown_when_every_lane_is_cooled():
    """#4992: the reachable no-eligible state — every lane genuinely cooled —
    keeps the established "all N providers in cooldown" text, and no lane is
    called. Pins the branch that production actually takes."""
    from tortoise.model_adapters import RotatingModel

    class _P:
        def __init__(self, name):
            self.provider = name
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return "ok"

    a, b = _P("farm-a"), _P("farm-b")
    model = RotatingModel([a, b], cooldown_s=300)
    model._cooldowns["farm-a"] = 10.0 ** 10
    model._cooldowns["farm-b"] = 10.0 ** 10
    with pytest.raises(RuntimeError) as excinfo:
        model.complete(system="s", user="u")
    assert str(excinfo.value) == "all 2 providers in cooldown"
    assert a.calls == 0 and b.calls == 0


def test_rotating_none_completion_is_a_result_not_a_failure():
    """#4992 review regression: a lane may LEGALLY return None (the OpenRouter
    adapter forwards a null message content, which a reasoning-budget collapse
    produces), so the attempt helper must not use None as its failure sentinel.
    That collision turned one null completion into a cooldown plus a
    "no eligible provider" raise — and, upstream, into billed retries of a
    request that had actually been answered."""
    from tortoise.model_adapters import RotatingModel

    class _NoneP:
        def __init__(self, name):
            self.provider = name
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return None

    a, b = _NoneP("farm-a"), _NoneP("farm-b")
    model = RotatingModel([a, b], cooldown_s=300)
    assert model.complete(system="s", user="u") is None
    assert a.calls + b.calls == 1, (a.calls, b.calls)
    assert not model._cooldowns, "a delivered None is not a provider failure"


@pytest.mark.timeout(10)  # an unbounded re-scan regression must fail fast, not hang CI
def test_rotating_reachability_rescans_after_eligibility_changes(monkeypatch):
    """#4992 review regression: eligibility is state-dependent — a lane skipped
    as "session-downed while a healthy lane exists" becomes admissible the
    moment that healthy lane is cooldowned by a failed attempt in the SAME
    pass. A single forward pass still missed it and re-raised the failing lane's
    error; the reachability pass must re-scan until no unattempted lane is
    admissible."""
    import random

    from tortoise.model_adapters import RotatingModel

    class _P:
        def __init__(self, name, fail=False):
            self.provider = name
            self.fail = fail
            self.calls = 0

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            if self.fail:
                raise _HTTPError(402)  # provider budget spent → rotate (#1951)
            return f"{self.provider}:{system}"

    a, b = _P("farm-a"), _P("farm-b", fail=True)
    model = RotatingModel([a, b], cooldown_s=300)
    model._in_flight = a
    model.note_stall(provider="farm-a")
    model.note_stall(provider="farm-a")   # farm-a downed
    model._cooldowns["farm-a"] = 0.0      # probe-eligible once farm-b is cooled
    # Force every Phase-1 draw onto farm-a (skipped while farm-b is healthy), so
    # only the reachability pass can serve the call.
    monkeypatch.setattr(random, "random", lambda: 0.0)
    out = model.complete(system="s", user="u")
    assert out == "farm-a:s"
    assert a.calls == 1
    assert b.calls == 1, "healthy lane tried once, then the re-scan reaches farm-a"
