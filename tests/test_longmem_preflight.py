"""M2 pre-flight gate tests (#1523, epic #1509): billing probe + 4xx fail-fast.

Runs offline — stubbed transports (the existing test_longmem_runner.py
pattern), no real keys, embedded FalkorDBLite for the run-loop tests. The
error-class taxonomy is consumed from P2's production module
(``tortoise.model_adapters`` — the M2 plan's provisional-copy hedge is
obsolete; D1: one taxonomy, no divergence).

The ``run_main`` invocation below additionally waives the DENSE-leg gate
(``--skip-preflight``, #4718): its subject is the reader/judge pre-flight
block, which ``--mock`` already skips, so the run must not depend on
sentence-transformers or the cached model. ``--mock`` alone is not a dense-leg
waiver since #4718.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.longmem_eval.judge import MockJudge  # noqa: E402, RUF100
from tools.longmem_eval.preflight import (  # noqa: E402, RUF100
    PROBE_SYSTEM,
    PROBE_USER,
    FatalProviderError,
    PreflightError,
    check_judge_key,
    ping_model,
    run_preflight,
)
from tools.longmem_eval.reader import MockReader  # noqa: E402, RUF100
from tools.longmem_eval.run import (
    _print_summary,
    run_evaluation,
    run_main,
)
from tortoise.model_adapters import (  # noqa: E402, RUF100
    FATAL_STATUS_CODES,
    LlmErrorClass,
    classify_llm_error,
    is_fatal,
    is_transient,
)

MINI = Path(__file__).parent / "fixtures" / "longmemeval_mini.json"


def _pin_embedder_available(monkeypatch) -> None:
    """Pin the DENSE leg AVAILABLE (#4718).

    Since #4718 the dense-leg gate runs FIRST and aborts a run that requires
    the leg with ``SystemExit(1)`` when the embedder is unusable — so a test
    whose subject is the reader/judge gate must pin the dense leg out of the
    way, or it short-circuits on any host without sentence-transformers / the
    cached model. The double answers ``encode(["probe"])`` with one 384-dim
    vector, which is all ``_preflight_embedder`` inspects.

    ``--skip-preflight`` is NOT an option here: it waives the reader/judge
    gate too (``run_main`` records a skipped block when either flag is set),
    which is precisely the gate under test.
    """
    from tortoise.embeddings import EmbeddingModel

    class _FakeEmbedder:
        def encode(self, texts):
            return [[0.0] * 384 for _ in texts]

    monkeypatch.setattr(EmbeddingModel, "get",
                        staticmethod(lambda load_timeout=None: _FakeEmbedder()))


def _mini() -> list[dict]:
    return json.loads(MINI.read_text(encoding="utf-8"))


def _http_err(status: int) -> requests.exceptions.HTTPError:
    """requests-style HTTPError carrying ``response.status_code`` (the shape
    ``tortoise.model_adapters._http_status`` reads)."""
    exc = requests.exceptions.HTTPError(f"HTTP {status}")
    exc.response = type("_R", (), {"status_code": status})()
    return exc


def _set_all_keys(monkeypatch) -> None:
    """All four provider keys set (dummy) so build_reader/build_judge pass."""
    for k in ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
              "GEMINI_API_KEY"):
        monkeypatch.setenv(k, "sk-test")


# ── Stub transports (recording / ok / fatal) ───────────────────────────────

class _RecordingExtractor:
    id = "deepseek/deepseek-v4-flash"
    provider = "deepseek-direct"
    key_env = "DEEPSEEK_API_KEY"

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def complete(self, *, system: str, user: str) -> str:
        self.calls.append((system, user))
        return "probe digest ok"


class _RecordingReader:
    model_id = "deepseek/deepseek-v4-flash"
    model_spec = "openrouter:deepseek/deepseek-v4-flash"
    provider = "openrouter"
    key_env = "OPENROUTER_API_KEY"

    def __init__(self):
        self.calls: list[str] = []

    def ping(self, probe: str) -> str:
        self.calls.append(probe)
        return "probe answer ok"


class _RecordingJudge:
    model_id = "gpt-4o-2024-08-06"
    model_spec = "openai:gpt-4o-2024-08-06"
    provider = "openai"
    key_env = "OPENAI_API_KEY"

    def __init__(self):
        self.calls: list[str] = []

    def ping(self, probe: str) -> str:
        self.calls.append(probe)
        return "yes"


class _OkExtractor(_RecordingExtractor):
    pass


# ── Pre-flight gate: one realistic completion per model, before the loop ──

def test_preflight_pings_each_model_once(monkeypatch):
    """run_preflight pings the extractor once (S1-shaped), the reader once
    and the judge once; every check reports status ok with the model's
    resolved identity (E2E-2 / S1/2/3 integration)."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    reader, judge = _RecordingReader(), _RecordingJudge()
    extractor = _RecordingExtractor()
    result = run_preflight(reader=reader, judge=judge,
                           extractor_model=extractor)
    assert result["status"] == "ok"
    assert [c["what"] for c in result["checks"]] == [
        "judge-key", "extractor-billing-probe", "reader", "judge"]
    assert all(c["status"] == "ok" for c in result["checks"])
    # extractor: exactly ONE S1-shaped completion through its provider
    assert len(extractor.calls) == 1
    system, user = extractor.calls[0]
    assert system == PROBE_SYSTEM
    assert user == PROBE_USER
    # reader/judge: exactly ONE ping each with the probe user text
    assert reader.calls == [PROBE_USER]
    assert judge.calls == [PROBE_USER]
    by_what = {c["what"]: c for c in result["checks"]}
    assert by_what["extractor-billing-probe"]["provider"] == "deepseek-direct"
    assert by_what["extractor-billing-probe"]["model_id"] == "deepseek/deepseek-v4-flash"
    assert by_what["extractor-billing-probe"]["latency_ms"] >= 0
    assert by_what["reader"]["model_id"] == "deepseek/deepseek-v4-flash"


def test_preflight_probe_through_the_router_absorbs_a_primary_402(monkeypatch):
    """#16050: the production probe goes through ``RoutingModel``, so a primary
    HTTP 402 is SERVED BY THE BACKUP and the gate reports ``ok`` — with
    ``route`` naming the lane that answered, not just the configured primary.

    This is the behaviour the widened billing failover creates, and it is the
    reason ``route`` is recorded on the probe result: ``provider`` is the
    CONFIGURED primary (``deepseek-direct``) even when OpenRouter served, so a
    pass with no ``route`` would be indistinguishable from a funded primary.

    The gate's verdict is still correct — the extractor lane completes a
    request — and the empty primary is reported by the
    ``PROVIDER_BILLING_EXHAUSTED`` operator alert instead. With NO fallback the
    refusal escapes and stays fatal, which
    ``test_billing_probe_402_is_fatal`` pins on the bare-adapter shape.

    REDs on the pre-#16050 tree: the primary's 402 was re-raised, so the gate
    threw PreflightError instead of serving the probe from the backup.
    """
    from tortoise.model_adapters import RoutingModel, _reset_failover_cooldown

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    class _CappedPrimary(_RecordingExtractor):
        def complete(self, **kw):
            raise _http_err(402)

    class _Backup(_RecordingExtractor):
        provider = "openrouter"
        key_env = "OPENROUTER_API_KEY"

        def complete(self, *, system: str, user: str,
                     max_tokens: int | None = None) -> str:
            # ``max_tokens`` is what the routing wrapper forwards; a stub that
            # omits it raises TypeError, which the taxonomy reads as transient
            # and the gate silently reports as a non-fatal blip.
            self.calls.append((system, user))
            return "probe digest ok (backup)"

    _reset_failover_cooldown()
    router = RoutingModel(_CappedPrimary(), _Backup(), cooldown_s=0)
    result = run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                           extractor_model=router)
    assert result["status"] == "ok", result
    probe = {c["what"]: c for c in result["checks"]}["extractor-billing-probe"]
    assert probe["status"] == "ok"
    assert probe["provider"] == "deepseek-direct", (
        "provider stays the CONFIGURED primary (the D8 receipt contract)")
    assert probe["route"] == "openrouter", (
        "route must name the lane that actually served — without it a "
        "backup-served probe looks identical to a funded primary")
    assert router.failover_used is True

    # The FATAL shape names the leg that RAISED, not the configured primary: a
    # transient on the primary fails over, the BACKUP then refuses with a 401,
    # and the operator must be pointed at `openrouter` to re-key it.
    class _DeadPrimary(_RecordingExtractor):
        def complete(self, **kw):
            raise requests.ConnectionError("reset")

    class _BadKeyBackup(_RecordingExtractor):
        provider = "openrouter"
        key_env = "OPENROUTER_API_KEY"

        def complete(self, *, system: str, user: str,
                     max_tokens: int | None = None) -> str:
            raise _http_err(401)

    _reset_failover_cooldown()
    router2 = RoutingModel(_DeadPrimary(), _BadKeyBackup(), cooldown_s=0)
    with pytest.raises(PreflightError) as ei:
        run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                      extractor_model=router2)
    fatal_probe = ei.value.failures[0]
    assert fatal_probe["status"] == "fatal"
    assert fatal_probe["route"] == "openrouter", (
        "a refusal must be attributed to the lane that raised it — the "
        "wrapper's `route` still reads the configured primary here")


def test_preflight_probe_names_the_primary_again_after_a_failover(monkeypatch):
    """#16050: ``route`` follows the lane that ANSWERED, not the wrapper's
    sticky ACTIVE route.

    ``RoutingModel.route`` flips forward on failover and is never restored —
    the restore lives only in ``_call``'s ``if failover:`` arm, so the sticky
    value survives a half-open probe that the PRIMARY serves. A probe reading
    ``route`` straight off the wrapper would therefore claim the backup served a
    call the primary answered: the exact inverse of the mis-report ``route``
    exists to prevent. ``last_route`` is the wrapper's own "route of the most
    recent call", so ``ping_model`` resolves that first.

    Sequence: primary 402 → sticky failover (route="openrouter") → the fallback
    cools from its own abort while the primary's cooldown lapses → Site 1's
    half-open probe is served by the primary. REDs if ``ping_model`` reads the
    active ``route`` again.
    """
    from tortoise.model_adapters import (
        RoutingModel,
        _note_failure,
        _reset_failover_cooldown,
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    class _FlakyPrimary(_RecordingExtractor):
        def __init__(self):
            super().__init__()
            self.n = 0

        def complete(self, *, system: str, user: str,
                     max_tokens: int | None = None) -> str:
            self.n += 1
            if self.n == 1:
                raise _http_err(402)
            self.calls.append((system, user))
            return "probe digest ok (primary)"

    class _Backup(_RecordingExtractor):
        provider = "openrouter"
        key_env = "OPENROUTER_API_KEY"

        def complete(self, *, system: str, user: str,
                     max_tokens: int | None = None) -> str:
            # The routing wrapper forwards `max_tokens`; a stub that omits it
            # raises TypeError, which the taxonomy reads as TRANSIENT.
            self.calls.append((system, user))
            return "probe digest ok (backup)"

    _reset_failover_cooldown()
    primary, backup = _FlakyPrimary(), _Backup()
    router = RoutingModel(primary, backup, cooldown_s=300)

    first = ping_model(router, what="extractor-billing-probe")
    assert first["status"] == "ok"
    assert first["route"] == "openrouter", first
    assert router.route == "openrouter"

    # Site 1's state (#2384 option A): sticky failover stays set, the primary's
    # cooldown has lapsed, and the FALLBACK is cooling from its own abort — so
    # exactly one probe goes back to the primary.
    _reset_failover_cooldown()
    router._failed_over = True
    _note_failure(backup.provider, 300)

    second = ping_model(router, what="extractor-billing-probe")
    try:
        assert second["status"] == "ok"
        assert router.last_route == "deepseek-direct"
        assert router.route == "openrouter", (
            "the sticky active route is NOT restored by the probe — that is the "
            "bug this assertion exists to expose")
        assert second["route"] == "deepseek-direct", (
            "the primary served this probe, so `route` must name it, not the "
            f"wrapper's sticky active route: {second}")
    finally:
        # The 300 s cooldown seeded above is PROCESS-GLOBAL (`_FAILOVER_COOLDOWN`),
        # the same hazard `test_4860_capture_key_limit_failover.py` fixes on the
        # way in AND out — clear it here or a later test that expects an
        # `openrouter`-named primary to be TRIED is silently routed to its
        # fallback for the rest of the run.
        _reset_failover_cooldown()


def test_preflight_mock_mode_skips():
    """--mock → the gate is a no-op: skipped dict, zero transport calls."""
    result = run_preflight(reader=MockReader(), judge=MockJudge(), mock=True)
    assert result["status"] == "skipped"
    assert result["mock"] is True
    assert result["checks"] == []


def test_retrieval_only_still_gates_the_extractor_lane(monkeypatch):
    """#8486 F3 (review finding 3). ``--retrieval-only`` skips the READER and
    JUDGE checks because neither is called — but extraction is a THIRD, paid
    lane, gated on ``ingest_mode == "v2"`` alone (never on ``retrieval_only``),
    and this probe is that lane's only presence/billing gate.

    RED before the fix: ``run_preflight`` returned ``skipped`` BEFORE building
    any check, so ``--retrieval-only --ingest-mode v2`` with a missing or
    capped extractor key went from a fast pre-flight failure to a per-question
    failure after the dataset load and the embedder gate — the precise failure
    mode D2 exists to prevent."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    extractor = _RecordingExtractor()
    result = run_preflight(reader=None, judge=None,
                           extractor_model=extractor, retrieval_only=True)
    assert result["status"] == "ok"
    assert result["retrieval_only"] is True
    assert [c["what"] for c in result["checks"]] == [
        "extractor-billing-probe"]
    # the lane really WAS probed — one S1-sized completion through it
    assert len(extractor.calls) == 1
    assert extractor.calls[0] == (PROBE_SYSTEM, PROBE_USER)


def test_retrieval_only_with_a_failing_extractor_fails_the_gate(monkeypatch):
    """The gate must still FAIL CLOSED when the extractor lane is unavailable —
    a probe that runs but cannot fail is not a gate (#8486 F3 review finding 3).

    Same 402 shape as ``test_billing_probe_402_is_fatal``: a capped billing key
    is the ordinary way this lane goes dark."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")

    class _FatalExtractor(_RecordingExtractor):
        def complete(self, **kw):
            raise _http_err(402)

    with pytest.raises(PreflightError) as ei:
        run_preflight(reader=None, judge=None,
                      extractor_model=_FatalExtractor(), retrieval_only=True)
    assert len(ei.value.failures) == 1
    assert ei.value.failures[0]["status"] == "fatal"
    assert "extractor-billing-probe" in str(ei.value)


def test_retrieval_only_without_an_extractor_is_still_a_noop():
    """The F3 win is preserved: with deterministic ingest a retrieval-only run
    makes NO LLM call at all, so there is genuinely nothing to gate and no
    credential to demand."""
    result = run_preflight(reader=None, judge=None, retrieval_only=True)
    assert result["status"] == "skipped"
    assert result["retrieval_only"] is True
    assert result["checks"] == []


def test_run_main_records_preflight_block(tmp_path, capsys):
    """The pre-flight result rides report['preflight'] (additive kwarg) and
    the summary prints the gate line."""
    _, report = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
        preflight={"status": "ok", "checks": []})
    assert report["preflight"]["status"] == "ok"
    _print_summary(report)
    out = capsys.readouterr().out
    assert "pre-flight gate:           ok" in out


def test_run_main_mock_records_skipped_preflight(tmp_path):
    """--mock through run_main records the skipped gate block in the report.

    ``--skip-preflight`` waives only the DENSE-leg gate (#4718); the
    reader/judge block stays keyed on ``--mock`` (run.py records
    ``reason="mock"`` and ``mock=True`` whenever ``--mock`` is set), so the
    two assertions below are the same ones ``--mock`` alone produces — the
    test's subject is unchanged, it just no longer needs the embedder.
    """
    out = tmp_path / "report.json"
    report = run_main(["--data", str(MINI), "--limit", "1", "--split", "s",
                       "--mock", "--skip-preflight", "--output", str(out)])
    assert report["preflight"]["status"] == "skipped"
    assert report["preflight"]["mock"] is True
    assert report["preflight"]["reason"] == "mock"  # not "skip-preflight"


def test_skip_preflight_flag_bypasses_gate(monkeypatch, tmp_path):
    """--skip-preflight bypasses the gate (debugging only) and records the
    skipped block — run_preflight must not be called."""
    _set_all_keys(monkeypatch)
    import tools.longmem_eval.run as run_mod

    seen: dict = {}

    def _no_preflight(**kw):  # pragma: no cover — must never be called
        seen["preflight_called"] = True
        raise AssertionError("gate must not run under --skip-preflight")

    def _stub_eval(instances, **kw):
        seen["preflight_arg"] = kw.get("preflight")
        return [], {"n_questions": 0, "split": "s", "accuracy": {},
                    "retrieval": {}, "latency_ms": {}, "methodology": {},
                    "failures": [], "n_failed": 0, "outcomes": [],
                    "preflight": kw.get("preflight")}

    monkeypatch.setattr(run_mod, "run_preflight", _no_preflight)
    monkeypatch.setattr(run_mod, "run_evaluation", _stub_eval)
    monkeypatch.setattr(run_mod, "_print_summary", lambda r: None)
    run_mod.run_main(["--data", str(MINI), "--limit", "1", "--split", "s",
                      "--skip-preflight", "--output", str(tmp_path / "r.json")])
    assert "preflight_called" not in seen
    assert seen["preflight_arg"]["status"] == "skipped"
    assert seen["preflight_arg"]["reason"] == "skip-preflight"


# ── Billing probe: S1-sized, 402 distinct from per-request cap (D3) ───────

def test_billing_probe_is_s1_shaped():
    """Token budgets asserted: PROBE_SYSTEM ≤ 2000 / PROBE_USER ≤ 500 tokens
    (whitespace estimator + markup allowance) — the probe mirrors S1_TMPL's
    digest instruction at ~1/10 scale (see tortoise/extractor_v2.py)."""
    assert len(PROBE_SYSTEM.split()) <= 2000
    assert len(PROBE_USER.split()) <= 500
    assert "summariz" in PROBE_SYSTEM.lower()  # digest-shaped instruction
    assert "user:" in PROBE_USER and "assistant:" in PROBE_USER


def test_billing_probe_402_is_fatal(monkeypatch):
    """Extractor billing probe 402 → PreflightError naming the extractor
    check (a mid-run 402 after a successful probe is provably BALANCE)."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    class _FatalExtractor(_OkExtractor):
        def complete(self, **kw):
            raise _http_err(402)

    with pytest.raises(PreflightError) as ei:
        run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                      extractor_model=_FatalExtractor())
    assert len(ei.value.failures) == 1
    assert ei.value.failures[0]["status"] == "fatal"
    msg = str(ei.value)
    assert "extractor-billing-probe" in msg
    assert "402" in msg


# ── 401/402/403 fatal-class abort (pre-flight) ────────────────────────────

@pytest.mark.parametrize("status", [401, 402, 403])
def test_preflight_fatal_401_402_403_abort(monkeypatch, status):
    """Each fatal status → PreflightError listing the failing check + status
    (E2E-2: the gate aborts with a clear message; no question executes)."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    class _FatalExtractor(_OkExtractor):
        def complete(self, **kw):
            raise _http_err(status)

    with pytest.raises(PreflightError) as ei:
        run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                      extractor_model=_FatalExtractor())
    msg = str(ei.value)
    assert str(status) in msg
    assert ei.value.failures[0]["status"] == "fatal"


def test_run_main_preflight_failure_exits_nonzero(monkeypatch, tmp_path):
    """A failed gate → run_main exits non-zero and NO question executes.

    #4718: the dense leg is pinned AVAILABLE. This is a non-mock run, so it
    requires the leg; on a host with no embedder the dense-leg gate would
    raise ``SystemExit(1)`` on its own. ``--skip-preflight`` cannot be used
    instead — it skips that gate.

    The ``gate_called`` counter is what makes this test mean what it says:
    the dense-leg gate raises the SAME ``SystemExit(1)`` with ``executed == 0``,
    so on the two assertions alone the test cannot tell "the reader/judge gate
    was exercised" from "the dense gate short-circuited first" (review round 3
    demonstrated exactly that by swapping the pin for a ``None`` embedder — the
    assertions still passed).
    """
    _set_all_keys(monkeypatch)
    _pin_embedder_available(monkeypatch)
    import tools.longmem_eval.run as run_mod

    seen = {"gate_called": 0, "n": 0}

    def _fatal_gate(**kw):
        seen["gate_called"] += 1
        raise PreflightError([{
            "what": "extractor-billing-probe", "status": "fatal",
            "detail": "HTTPError: 402 Payment Required"}])

    def _must_not_run(*a, **k):  # pragma: no cover — gate must fail first
        seen["n"] += 1

    monkeypatch.setattr(run_mod, "run_preflight", _fatal_gate)
    monkeypatch.setattr(run_mod, "run_evaluation", _must_not_run)
    with pytest.raises(SystemExit) as ei:
        run_mod.run_main(["--data", str(MINI), "--limit", "1", "--split", "s",
                          "--output", str(tmp_path / "r.json")])
    assert ei.value.code == 1
    assert seen["gate_called"] == 1  # the subject was actually reached
    assert seen["n"] == 0  # nothing in the 500-Q loop started


# ── Judge key presence (explicit, config-only) ────────────────────────────

def test_preflight_judge_key_absent_explicit_message(monkeypatch):
    """OPENAI_API_KEY unset with the default judge spec → PreflightError whose
    message names OPENAI_API_KEY verbatim (E2E-2 negative)."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(PreflightError) as ei:
        run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                      extractor_model=_OkExtractor())
    msg = str(ei.value)
    assert "OPENAI_API_KEY" in msg
    assert "judge key missing" in msg
    assert any(c["what"] == "judge-key" for c in ei.value.failures)


def test_preflight_judge_key_present_ok(monkeypatch):
    """Key set → the judge-key check passes (config-only, no network)."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    result = run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                           extractor_model=_OkExtractor())
    judge_check = result["checks"][0]
    assert judge_check["what"] == "judge-key"
    assert judge_check["status"] == "ok"
    assert judge_check["key_env"] == "OPENAI_API_KEY"


def test_check_judge_key_resolves_spec_provider(monkeypatch):
    """A custom judge spec resolves its own key env var, not the default."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    class _OrJudge(_RecordingJudge):
        model_spec = "openrouter:deepseek/deepseek-v4-flash"

    assert check_judge_key(_OrJudge())["status"] == "ok"
    assert check_judge_key(_OrJudge())["key_env"] == "OPENROUTER_API_KEY"
    # the default spec still demands OPENAI_API_KEY
    with pytest.raises(PreflightError):
        run_preflight(reader=_RecordingReader(), judge=_RecordingJudge(),
                      extractor_model=_OkExtractor())


# ── Mid-run fail-fast (D4): fatal aborts, transient retries/records ───────

def test_midrun_fatal_aborts_run(tmp_path):
    """A fatal-class error on question 2 → FatalProviderError propagates out
    of run_evaluation (run ABORTED), never recorded in ``failures``."""
    class _FatalOnSecond(MockReader):
        def __init__(self):
            self.n = 0

        def answer(self, **kw):
            self.n += 1
            if self.n == 2:
                raise _http_err(402)
            return super().answer(**kw)

    with pytest.raises(FatalProviderError) as ei:
        run_evaluation(_mini()[:2], reader=_FatalOnSecond(), judge=MockJudge(),
                       ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
                       max_retries=2)
    msg = str(ei.value)
    assert "402" in msg
    assert "mini_msr_002" in msg  # the qid of the aborting question
    assert ei.value.where == "run-loop"


def test_midrun_transient_exhausted_still_records_failure(tmp_path):
    """Transient-exhausted (503) → recorded in ``failures`` and the run
    CONTINUES — the existing per-question isolation semantics (the
    test_single_question_failure_does_not_abort_run guard)."""
    class _TransientAlways(MockReader):
        def answer(self, **kw):
            raise _http_err(503)

    outcomes, report = run_evaluation(
        _mini()[:2], reader=_TransientAlways(), judge=MockJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), max_retries=0)
    assert outcomes == []
    assert report["n_failed"] == 2
    assert len(report["failures"]) == 2


def test_judge_transient_5xx_retried_then_ok(tmp_path, monkeypatch):
    """Verify-gate fix (judge reliability): a judge 503 is retried by
    _call_with_backoff and the question completes — never silently dropped.
    Backoff is shrunk surgically (base/cap, NOT the global time module —
    redislite's server-start wait loop depends on real time.sleep)."""
    import tools.longmem_eval.run as run_mod
    _real = run_mod._call_with_backoff

    def _fast(fn, *, what, retries, **kw):
        return _real(fn, what=what, retries=retries, base=0.01, cap=0.05)

    monkeypatch.setattr(run_mod, "_call_with_backoff", _fast)

    class _FlakyJudge(MockJudge):
        def __init__(self):
            self.n = 0

        def judge(self, **kw):
            self.n += 1
            if self.n <= 2:
                raise _http_err(503)
            return super().judge(**kw)

    outcomes, report = run_evaluation(
        _mini()[:2], reader=MockReader(), judge=_FlakyJudge(),
        ks=(5,), top_k=5, split="s", work_dir=str(tmp_path), max_retries=2)
    assert len(outcomes) == 2  # retried then OK — outcome present
    assert report["n_failed"] == 0
    assert report["failures"] == []


def test_judge_fatal_402_aborts(tmp_path):
    """A judge 402 mid-run → run aborts (never silently dropped, never
    retried — fatal re-raises before the backoff path)."""
    class _FatalJudge(MockJudge):
        def judge(self, **kw):
            raise _http_err(402)

    with pytest.raises(FatalProviderError) as ei:
        run_evaluation(_mini()[:2], reader=MockReader(), judge=_FatalJudge(),
                       ks=(5,), top_k=5, split="s", work_dir=str(tmp_path),
                       max_retries=2)
    assert "402" in str(ei.value)


# ── Taxonomy contract (D1): pinned against the P2 production module ───────

def test_error_classify_mapping():
    """Fatal = {401,402,403}; transient = {429, 5xx}; other classes are not
    misclassified. Runs against tortoise.model_adapters (P2 #1530) — the
    single source (the provisional-copy hedge is obsolete)."""
    assert frozenset({401, 402, 403}) == FATAL_STATUS_CODES
    for status in (401, 402, 403):
        exc = _http_err(status)
        assert classify_llm_error(exc) == LlmErrorClass.FATAL
        assert is_fatal(exc) and not is_transient(exc)
    for status in (429, 500, 502, 503, 504):
        exc = _http_err(status)
        assert classify_llm_error(exc) == LlmErrorClass.TRANSIENT
        assert is_transient(exc) and not is_fatal(exc)
    # non-HTTP transport errors are transient-safe; unknown → not fatal
    import urllib.error
    conn = urllib.error.URLError("connection reset")
    assert classify_llm_error(conn) == LlmErrorClass.TRANSIENT
    assert is_transient(conn) and not is_fatal(conn)
    assert classify_llm_error(RuntimeError("boom")) == LlmErrorClass.UNKNOWN
    assert not is_fatal(RuntimeError("boom"))
