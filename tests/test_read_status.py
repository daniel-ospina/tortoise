"""B6 (#3892) — the read path's not-silent status contract (search / recall).

One status per retrieval read, from the FOUR RECORDED terms (roadmap §7 item 9,
ADOPTED 2026-09-17): ``available | empty | degraded | unconfigured``. The
vocabulary's ONE home is ``tortoise/status_vocabulary.py`` (the client-boundary
contract); the read path consumes it and mints no term of its own. The
load-bearing property is that ``unconfigured`` (never declared) and ``degraded``
(configured but impaired) are never indistinguishable from ``empty`` (the store
answered and had nothing), and a failure is never returned as a successful
empty result.

MUTATION PROOF — the guard is shown to MOVE (the reverts and their verbatim
pytest output are recorded in the PR body / the lane report):

* **Collapse the failed path back onto empty** — make ``classify_read_status``
  return ``STATUS_EMPTY`` when the store was not reached, **and** map the SDK's
  ``_get_proj()`` and probe-failure sites to ``empty`` (the #3892 defect) →
  ``TestClassify::test_never_declared_is_unconfigured``,
  ``test_unconfigured_is_not_empty``, the end-to-end
  ``test_state_a_store_that_will_not_open_is_degraded``,
  ``test_state_real_unreachable_server_is_degraded`` and
  ``test_engine_read_path_never_reports_unconfigured`` RED. (The classifier
  change alone does not move the SDK-level ones — those sites write their term
  directly — so the mutation has to include them; that is why the end-to-end
  tests are named here.)
* **Re-fork the mapping** — make the configured-but-unreachable condition
  report ``unconfigured`` again (the pre-alignment read-path mapping) → the
  ``degraded`` tests and the cross-lane parity rows RED.
* **Drop the status write** — make ``_with_read_status`` a no-op → every
  state assertion that ROUTES THROUGH it REDs (``KeyError: 'status'``). The
  three tests that set the term directly on the ``_get_proj()`` failure path
  (two on ``tortoise_fts_query``, one on ``recall_state``) stay green under
  that mutation, as does the hosted-route ON test — it monkeypatches
  ``_data_sdk`` with a fake that writes the term itself, so the real
  ``_with_read_status`` is never invoked. #4028's vector-floor return is
  covered too (``test_state_vector_floor_empty_is_an_answered_read``): it is
  a data-returning path of ``tortoise_fts_query`` and REDs under this
  mutation like the rest.

These run on the embedded lane (``TORTOISE_TEST_CARVE_OUT=1``) or a
``TORTOISE_DB_URI`` (``tests/conftest.py`` session gate).
"""
from __future__ import annotations

import asyncio
import hashlib

import numpy as np
import pytest

from tortoise import status_vocabulary
from tortoise.embeddings import EmbeddingModel
from tortoise.read_status import (
    READ_STATUSES,
    STATUS_AVAILABLE,
    STATUS_DEGRADED,
    STATUS_EMPTY,
    STATUS_UNCONFIGURED,
    classify_leg_trace,
    classify_read_status,
    combine_read_statuses,
    read_status_enabled,
)


def _leg(leg, ran, degraded, reason, count=0):
    return {"leg": leg, "ran": ran, "degraded": degraded,
            "reason": reason, "count": count}


def _no_embedder(monkeypatch):
    """The dense leg cannot run — the #2573/#2898 degrade class."""
    monkeypatch.setattr(
        EmbeddingModel, "get", classmethod(lambda cls, load_timeout=None: None))


class _StubEmbedder:
    """Deterministic 384-dim encoder — a healthy embedder with no HF load.

    Same shape as ``tests/test_2952_degraded_read.py::_FakeEmbedder``, kept
    local so this module carries no cross-test import. Every text maps to a
    sha256-derived vector, so a query and a document are never cosine-1.0 —
    which is what lets a floor of 1.0 empty the leg deterministically.
    """

    DIM = 384

    def encode(self, texts, batch_size=32, show_progress_bar=False):
        rows = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            raw = (digest * (self.DIM // len(digest) + 1))[:self.DIM]
            rows.append(np.frombuffer(raw, dtype=np.uint8).astype(np.float64))
        return np.asarray(rows)


def _pin_embedder(monkeypatch):
    """Pin a HEALTHY deterministic embedder so the dense leg actually RUNS.

    Patches the singleton, which both the store write path
    (``compute_embedding`` → ``_encode``) and the query path resolve through,
    so a created Point carries a vector and the query gets one too.
    """
    embedder = _StubEmbedder()
    monkeypatch.setattr(
        EmbeddingModel, "get",
        classmethod(lambda cls, load_timeout=None: embedder))
    EmbeddingModel._reset()
    return embedder


def _unopenable_store(monkeypatch, sdk):
    """Make the store's OPEN fail the way a real outage does.

    ``FalkorProjection.__init__`` calls ``_auto_health_recover()``, which
    raises ``RuntimeError`` when a DECLARED server is unreachable (or a
    declared embedded file cannot be opened) — so ``_get_proj()`` raising IS
    what a configured-but-down store looks like on the read path.
    """
    def _health_check_failed():
        raise RuntimeError(
            "DB health check failed on open (server/production mode).")

    monkeypatch.setattr(sdk, "_get_proj", _health_check_failed)


class TestVocabulary:
    """The vocabulary is RECORDED — these four and nothing else."""

    def test_exactly_the_four_recorded_terms(self):
        assert set(READ_STATUSES) == {
            "available", "empty", "degraded", "unconfigured"}
        assert len(READ_STATUSES) == 4

    def test_read_statuses_is_the_client_boundary_term_set(self):
        # The read path does not own a copy of the vocabulary — it re-exports
        # the recording home's published set (#3805 / PR #4044).
        assert READ_STATUSES is status_vocabulary.CLIENT_STATUS_TERMS
        assert set(status_vocabulary.CONDITIONS) == set(READ_STATUSES)

    def test_status_field_is_off_by_default(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_READ_STATUS", raising=False)
        assert read_status_enabled() is False

    @pytest.mark.parametrize("value", ["0", "", "off", "no", "false"])
    def test_falsy_values_leave_the_field_off(self, monkeypatch, value):
        monkeypatch.setenv("TORTOISE_READ_STATUS", value)
        assert read_status_enabled() is False

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE", " On "])
    def test_truthy_values_turn_the_field_on(self, monkeypatch, value):
        monkeypatch.setenv("TORTOISE_READ_STATUS", value)
        assert read_status_enabled() is True


class TestCrossLaneParity:
    """The same condition names the same term on both surfaces (#3805).

    ``tortoise.status_vocabulary`` is the ONE home of the four terms and of
    the boundary's mapping, and the client surfaces
    (``client/tortoise_client/cli.py``, ``tortoise/tortoise_client.py``) import
    it. For each condition BOTH trees can express, these rows assert that the
    read path's classifier and the boundary's classifier return the same term.
    """

    @pytest.mark.parametrize(
        "condition,read_kwargs,vocab_kwargs",
        [
            ("reached and returned content",
             dict(reached=True, hit_count=3, degraded=False),
             dict(configured=True, reached=True, hits=3)),
            ("reached and returned nothing",
             dict(reached=True, hit_count=0, degraded=False),
             dict(configured=True, reached=True, hits=0)),
            ("configured but unreachable",
             dict(configured=True, reached=False, hit_count=0, degraded=False),
             dict(configured=True, reached=False, hits=0)),
            ("never declared",
             dict(configured=False, reached=False, hit_count=0,
                  degraded=False),
             dict(configured=False, reached=False, hits=0)),
        ],
    )
    def test_read_path_term_equals_client_boundary_term(
            self, condition, read_kwargs, vocab_kwargs):
        assert (classify_read_status(**read_kwargs)
                == status_vocabulary.classify(**vocab_kwargs)), condition

    def test_a_leg_that_did_not_run_is_the_boundary_degraded_term(self):
        # The four terms name no "the store answered but not every leg did"
        # condition. It is carried as `degraded` — the recorded term for an
        # impaired memory — and no fifth term is coined for it.
        assert classify_read_status(
            reached=True, hit_count=3, degraded=True
        ) == status_vocabulary.STATUS_DEGRADED

    def test_the_read_path_overrides_a_contradictory_configured_false(self):
        """The ONE row the two implementations can disagree on, pinned.

        ``configured=False`` beside a read that ANSWERED is self-
        contradictory, and a read that answered proves a store was declared.
        The read path re-normalises it to ``available``/``empty``; the
        boundary's ``classify`` returns ``unconfigured`` from a flat
        configuration-first check. The read path's resolution is the intended
        one (the vocabulary's invariant), and it is recorded here rather than
        left as a silent second mapping.
        """
        assert status_vocabulary.classify(
            configured=False, reached=True, hits=3
        ) == status_vocabulary.STATUS_UNCONFIGURED
        assert classify_read_status(
            configured=False, reached=True, hit_count=3,
            degraded=False) == status_vocabulary.STATUS_AVAILABLE

    def test_the_client_surfaces_share_the_boundary_terms_and_exit_split(
            self):
        """The boundary half is the REAL client lane, not a copy.

        ``tortoise/tortoise_client.py`` (the S9 skill-wiring client) imports
        the terms from the home module, and its exit-code map is the
        #3832/D5 split the vocabulary exists to protect: ``degraded`` (off by
        outage) and ``unconfigured`` (off by policy) must stay DISTINCT. This
        asserts the client module's binding to that home and the split.
        """
        from tortoise import tortoise_client

        assert tortoise_client.status_vocabulary is status_vocabulary
        assert (tortoise_client.STATUS_DEGRADED
                == status_vocabulary.STATUS_DEGRADED)
        assert (tortoise_client.STATUS_UNCONFIGURED
                == status_vocabulary.STATUS_UNCONFIGURED)
        codes = tortoise_client._STATUS_EXIT_CODES
        assert set(codes) == set(status_vocabulary.CLIENT_STATUS_TERMS)
        assert codes[status_vocabulary.STATUS_DEGRADED] != codes[
            status_vocabulary.STATUS_UNCONFIGURED]


class TestClassify:
    """The four conditions mapped to the classifier, one test per state."""

    def test_available_when_reached_with_hits(self):
        assert classify_read_status(
            reached=True, hit_count=3, degraded=False) == STATUS_AVAILABLE

    def test_empty_when_reached_with_no_hits(self):
        assert classify_read_status(
            reached=True, hit_count=0, degraded=False) == STATUS_EMPTY

    def test_degraded_when_a_leg_did_not_run(self):
        assert classify_read_status(
            reached=True, hit_count=3, degraded=True) == STATUS_DEGRADED

    def test_degraded_outranks_empty(self):
        # A leg did not run ⇒ "nothing matched" is NOT established.
        assert classify_read_status(
            reached=True, hit_count=0, degraded=True) == STATUS_DEGRADED

    def test_configured_but_unreachable_is_degraded_not_unconfigured(self):
        # B3's client boundary wins: `unconfigured` = never declared;
        # `degraded` = configured but the store did not answer.
        assert classify_read_status(
            reached=False, hit_count=0, degraded=False) == STATUS_DEGRADED
        assert classify_read_status(
            reached=False, hit_count=0, degraded=True) == STATUS_DEGRADED

    def test_never_declared_is_unconfigured(self):
        assert classify_read_status(
            configured=False, reached=False, hit_count=0,
            degraded=False) == STATUS_UNCONFIGURED

    def test_unconfigured_is_not_empty(self):
        # THE load-bearing property of the read path.
        assert classify_read_status(
            configured=False, reached=False, hit_count=0,
            degraded=False) != STATUS_EMPTY
        assert classify_read_status(
            reached=True, hit_count=0, degraded=False) == STATUS_EMPTY

    def test_a_read_that_answered_is_never_unconfigured(self):
        # The vocabulary's invariant, enforced at the classifier itself: a
        # read that reached the store (or returned rows) PROVES a store was
        # declared, whatever the caller passed for `configured`.
        assert classify_read_status(
            configured=False, reached=True, hit_count=3,
            degraded=False) == STATUS_AVAILABLE
        assert classify_read_status(
            configured=False, reached=True, hit_count=0,
            degraded=False) == STATUS_EMPTY
        assert classify_leg_trace(
            [], hit_count=3, configured=False) == STATUS_AVAILABLE

    def test_breaker_open_trace_is_degraded_not_unconfigured(self):
        # A trace whose legs were all skipped by a tripped breaker is a store
        # that is configured but did not answer: `degraded`. Only a store that
        # was never declared is `unconfigured`.
        trace = [_leg("fts", False, True, "breaker_open", 0),
                 _leg("structural", False, True, "breaker_open", 0)]
        assert classify_leg_trace(trace, hit_count=0) == STATUS_DEGRADED
        assert classify_leg_trace(
            trace, hit_count=0, configured=False) == STATUS_UNCONFIGURED

    def test_leg_trace_available(self):
        trace = [_leg("fts", True, False, "ok", 2),
                 _leg("vector", True, False, "ok", 1),
                 _leg("structural", True, False, "empty_results", 0)]
        assert classify_leg_trace(trace, hit_count=2) == STATUS_AVAILABLE

    def test_leg_trace_empty(self):
        trace = [_leg("fts", True, False, "empty_results", 0),
                 _leg("structural", True, False, "empty_results", 0)]
        assert classify_leg_trace(trace, hit_count=0) == STATUS_EMPTY

    def test_leg_trace_degraded_dense_leg_skipped(self):
        trace = [_leg("vector", False, True, "no_embedder", 0),
                 _leg("fts", True, False, "ok", 1)]
        assert classify_leg_trace(trace, hit_count=1) == STATUS_DEGRADED

    def test_leg_trace_all_legs_failed_is_degraded(self):
        # The store was configured (a leg trace only exists once the read path
        # has a projection object) and no leg answered: off by OUTAGE, which
        # the recorded vocabulary names `degraded` — never `unconfigured`,
        # which is reserved for a store that was never declared.
        trace = [_leg("fts", True, True, "query_failed", 0),
                 _leg("vector", False, True, "breaker_open", 0),
                 _leg("structural", True, True, "query_failed", 0)]
        assert classify_leg_trace(trace, hit_count=0) == STATUS_DEGRADED
        assert classify_leg_trace(
            trace, hit_count=0, configured=False) == STATUS_UNCONFIGURED

    def test_probe_proof_makes_an_unanswered_read_empty_not_degraded(self):
        # No leg answered and nothing came back, but the bounded probe proved
        # the store ANSWERS: the honest term is `empty` (reached, nothing
        # matched). Without that proof the same trace derives no reachability
        # and is `degraded`.
        assert classify_leg_trace([], hit_count=0) == STATUS_DEGRADED
        assert classify_leg_trace(
            [], hit_count=0, reached=True) == STATUS_EMPTY

    def test_results_bearing_fallback_is_degraded(self):
        trace = [_leg("fts", True, False, "ok", 1),
                 _leg("fallback", True, True, "tfidf_snapshot", 2)]
        assert classify_leg_trace(trace, hit_count=2) == STATUS_DEGRADED

    def test_zero_count_fallback_is_not_degraded(self):
        # the #2952 rule: a recovery that found nothing disqualifies nothing,
        # so an honest no-match read stays `empty` on a healthy store.
        trace = [_leg("structural", True, False, "empty_results", 0),
                 _leg("fallback", True, True, "no_fallback_applicable", 0)]
        assert classify_leg_trace(trace, hit_count=0) == STATUS_EMPTY

    def test_non_dict_entries_are_ignored(self):
        assert classify_leg_trace(["junk", None, 5], hit_count=1) == STATUS_AVAILABLE


class TestCombine:
    """The composite (Points + Objects) recall read coalesces its legs."""

    def test_none_when_nothing_present(self):
        assert combine_read_statuses(None, None) is None

    def test_available_beats_empty(self):
        assert combine_read_statuses(
            STATUS_AVAILABLE, STATUS_EMPTY) == STATUS_AVAILABLE

    def test_unconfigured_beats_everything(self):
        # only when NO leg reached the store is the composite unconfigured —
        # see test_reached_leg_beats_unconfigured for the other direction
        assert combine_read_statuses(
            STATUS_UNCONFIGURED, STATUS_UNCONFIGURED) == STATUS_UNCONFIGURED
        assert combine_read_statuses(
            STATUS_UNCONFIGURED, None) == STATUS_UNCONFIGURED

    def test_reached_leg_beats_unconfigured(self):
        # P1/P2 review fix: a composite read that returned hits (or answered
        # with an empty result) cannot simultaneously report `unconfigured` —
        # the store WAS reached, so the leg that could not be reached makes the
        # read incomplete (`degraded`), not absent.
        assert combine_read_statuses(
            STATUS_AVAILABLE, STATUS_UNCONFIGURED) == STATUS_DEGRADED
        assert combine_read_statuses(
            STATUS_EMPTY, STATUS_UNCONFIGURED) == STATUS_DEGRADED
        assert combine_read_statuses(
            STATUS_DEGRADED, STATUS_UNCONFIGURED) == STATUS_DEGRADED

    def test_degraded_beats_available(self):
        assert combine_read_statuses(
            STATUS_AVAILABLE, STATUS_DEGRADED) == STATUS_DEGRADED

    def test_both_empty(self):
        assert combine_read_statuses(STATUS_EMPTY, STATUS_EMPTY) == STATUS_EMPTY


class TestReadPathStates:
    """One end-to-end test per state, on the shipped search read path."""

    def test_state_available_store_reached_and_hits_returned(
            self, sdk_factory, monkeypatch):
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            out: dict = {}
            rows = sdk._tortoise_fts_query(
                None, kind="statement", read_status_out=out, limit=5)
            assert rows
            assert out["status"] == STATUS_AVAILABLE
        finally:
            sdk.close()

    def test_state_empty_store_reached_and_nothing_matched(
            self, sdk_factory, monkeypatch):
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            out: dict = {}
            rows = sdk._tortoise_fts_query(
                None, kind="no_such_kind", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] == STATUS_EMPTY
        finally:
            sdk.close()

    def test_state_vector_floor_empty_is_an_answered_read(
            self, sdk_factory, monkeypatch):
        """#4028's floor-emptied vector leg is an ANSWER, and every answer
        carries a term.

        The merge that composed main's ``relevance_floor_empty`` return with
        this branch's status sink left that one data-returning branch
        unwrapped — so the hosted route's unguarded ``status_out["status"]``
        raised ``KeyError`` (a 500 on the public route) whenever the floor
        removed every neighbour. This drives the REAL ``tortoise_fts_query``:
        a healthy embedder puts a vector on the Point, the query has no FTS
        match, and a floor of 1.0 empties the vector leg — the exact state the
        composed branch exists for.
        """
        _pin_embedder(monkeypatch)
        monkeypatch.setenv("TORTOISE_VECTOR_MIN_SIMILARITY", "1.0")
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            out: dict = {}
            rows = sdk._tortoise_fts_query(
                "zzzqunmatchedtoken", read_status_out=out, limit=5)
            assert rows == []
            # the sink IS set, with a term from the four-term vocabulary
            assert out["status"] in READ_STATUSES
            # reached-and-nothing-relevant is `empty`, never a leg failure
            assert out["status"] == STATUS_EMPTY
        finally:
            sdk.close()

    def test_recall_state_never_emits_a_null_composite(
            self, sdk_factory, monkeypatch):
        """The composite guard: if a leg's return path ever escapes the
        status contract (the ``relevance_floor_empty`` return did, before the
        merge fix), ``combine_read_statuses(None, None)`` is ``None`` — and the
        composite sink must still carry a term from the four-term vocabulary,
        never ``null`` (the hosted route indexes it unguarded)."""
        sdk = sdk_factory()
        try:
            # simulate a leg whose return path writes no term
            monkeypatch.setattr(
                sdk, "_tortoise_fts_query", lambda *a, **k: [])
            out: dict = {}
            rows = sdk._recall_state("alpha", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] in READ_STATUSES
        finally:
            sdk.close()

    def test_state_degraded_dense_leg_skipped_and_results_still_returned(
            self, sdk_factory, monkeypatch):
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            base = sdk._tortoise_fts_query("alpha beta", limit=5)
            out: dict = {}
            rows = sdk._tortoise_fts_query(
                "alpha beta", read_status_out=out, limit=5)
            assert out["status"] == STATUS_DEGRADED
            # degraded ≠ nothing: the same rows survive the degraded read
            assert rows == base
            assert rows
        finally:
            sdk.close()

    def test_state_a_store_that_will_not_open_is_degraded(
            self, sdk_factory, monkeypatch):
        # `unconfigured` names a store that was NEVER DECLARED. The engine SDK
        # always resolves a store TARGET (a server URI, or the canonical
        # embedded path via `resolve_db_path()` / `FalkorProjection`'s no-arg
        # fallback), so a store that will not open is off by OUTAGE —
        # `degraded` — and the status is the answer, not an exception.
        sdk = sdk_factory()
        try:
            _unopenable_store(monkeypatch, sdk)
            out: dict = {}
            rows = sdk._tortoise_fts_query("alpha", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] == STATUS_DEGRADED
            assert out["status"] != STATUS_UNCONFIGURED
        finally:
            sdk.close()

    def test_state_real_unreachable_server_is_degraded(
            self, monkeypatch):
        """The LIVE case the mocked one stands in for: a declared but
        unreachable server. No mock of ``_get_proj`` — the SDK opens a real
        (closed) port, the health check fails, and the status must be
        ``degraded``, never `unconfigured`."""
        from tortoise.sdk import TortoiseSDK

        monkeypatch.setenv("TORTOISE_DB_URI",
                           "docker://:pw@127.0.0.1:1/tortoise_probe")
        monkeypatch.delenv("TORTOISE_DB_PATH", raising=False)
        monkeypatch.setenv("FLY_APP_NAME", "test")  # server mode → fail loud
        sdk = TortoiseSDK()
        try:
            assert sdk._db_uri is not None  # a target IS declared
            out: dict = {}
            rows = sdk._tortoise_fts_query("alpha", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] == STATUS_DEGRADED
            assert out["status"] != STATUS_UNCONFIGURED
        finally:
            sdk.close()

    def test_state_breaker_open_but_reachable_is_degraded_not_unconfigured(
            self, sdk_factory, monkeypatch):
        """A store that answers `RETURN 1` but whose in-process breakers are
        still open is a store with a skipped leg: `degraded`. `unconfigured`
        is reserved for a store that was NEVER DECLARED, and this one has a
        declared target. The store is deliberately empty and no leg returns
        rows, so the class comes from the skipped legs themselves."""
        _no_embedder(monkeypatch)
        from tortoise import search_engine

        monkeypatch.setattr(search_engine, "_breaker_allow", lambda leg: False)
        sdk = sdk_factory()
        try:
            out: dict = {}
            rows = sdk._tortoise_fts_query("alpha beta", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] == STATUS_DEGRADED
            assert out["status"] != STATUS_UNCONFIGURED
        finally:
            sdk.close()

    def test_engine_read_path_never_reports_unconfigured(
            self, sdk_factory, monkeypatch):
        """The alignment's honest consequence, pinned.

        `unconfigured` names a SET-UP GAP — no store / endpoint / key was ever
        declared. The engine SDK always resolves a store TARGET: a server URI,
        or the canonical embedded path via ``resolve_db_path()`` and
        ``FalkorProjection``'s no-arg fallback. So every engine read path
        lands on ``available`` / ``empty`` / ``degraded`` and never on
        ``unconfigured`` — including the two states that LOOK like it:
        a store that answered with nothing (``empty``) and a store that will
        not open (``degraded``). The term stays consumable at the classifier
        (``configured=False``); it is the client boundary that can reach it.
        """
        sdk = sdk_factory()
        try:
            _no_embedder(monkeypatch)
            # store answered, nothing matched -> empty (NOT unconfigured)
            out_e: dict = {}
            rows_e = sdk._tortoise_fts_query(
                None, kind="no_such_kind", read_status_out=out_e, limit=5)
            assert rows_e == []
            assert out_e["status"] == STATUS_EMPTY
            assert out_e["status"] != STATUS_UNCONFIGURED
        finally:
            sdk.close()
        sdk2 = sdk_factory()
        try:
            # store declared but will not open -> degraded (NOT unconfigured)
            _unopenable_store(monkeypatch, sdk2)
            out_u: dict = {}
            rows_u = sdk2._tortoise_fts_query(
                "alpha", read_status_out=out_u, limit=5)
            assert rows_u == []
            assert out_u["status"] == STATUS_DEGRADED
            assert out_u["status"] != STATUS_UNCONFIGURED
        finally:
            sdk2.close()
        # and the classifier still names the term for its one condition
        assert classify_read_status(
            configured=False, reached=False, hit_count=0,
            degraded=False) == STATUS_UNCONFIGURED

    def test_status_is_additive_and_the_default_response_is_unchanged(
            self, sdk_factory, monkeypatch):
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            base = sdk._tortoise_fts_query("alpha beta", limit=5)
            out: dict = {}
            with_status = sdk._tortoise_fts_query(
                "alpha beta", read_status_out=out, limit=5)
            # additive: asking for a status changes no returned row
            assert with_status == base
            assert out["status"] in READ_STATUSES
        finally:
            sdk.close()

    def test_recall_state_carries_the_composite_status(
            self, sdk_factory, monkeypatch):
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            out: dict = {}
            rows = sdk._recall_state(
                None, kind="no_such_kind", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] in READ_STATUSES
        finally:
            sdk.close()

    def test_recall_state_unopenable_store_is_degraded(
            self, sdk_factory, monkeypatch):
        sdk = sdk_factory()
        try:
            _unopenable_store(monkeypatch, sdk)
            out: dict = {}
            rows = sdk._recall_state("alpha", read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] == STATUS_DEGRADED
            assert out["status"] != STATUS_UNCONFIGURED
        finally:
            sdk.close()

    def test_recall_state_available_never_accompanies_zero_rows(
            self, sdk_factory, monkeypatch):
        """The status describes the read the caller RECEIVES: a rerank / floor
        that drops every candidate makes it `empty` (the store was reached and
        nothing matched), never `available`. Verified live before the fix:
        `recall_state(query=None, kind="statement", min_confidence=1.0)`
        returned 0 rows with `status='available'`."""
        _no_embedder(monkeypatch)
        sdk = sdk_factory()
        try:
            sdk._create_point("statement", "alpha beta gamma waves")
            assert sdk._recall_state(None, kind="statement", limit=5)  # rows exist
            out: dict = {}
            rows = sdk._recall_state(
                None, kind="statement", min_confidence=1.0,
                read_status_out=out, limit=5)
            assert rows == []
            assert out["status"] == STATUS_EMPTY
            assert out["status"] != STATUS_AVAILABLE
        finally:
            sdk.close()


class TestHostedSearchRoute:
    """The emitted field on the shipped /v1/search response."""

    def _patch_route(self, monkeypatch, term):
        import tortoise.hosted_api as hosted_api

        class _FakeSDK:
            def _get_proj(self):
                # #10602 review P1: a read route's SDK is constructed WITH its
                # projection attached (``_data_sdk_with_projection``), because
                # the cold open must ride the construction lane and not the read
                # lane's 8 s bound. `_data_sdk` is the documented seam these
                # tests patch to substitute the SDK, so the fake has to model
                # that attach — otherwise it is not a fake of the object these
                # routes now receive.
                return object()

            def _tortoise_fts_query(self, q, limit=10, read_status_out=None,
                                   _truncation_out=None, **_ignored):
                if read_status_out is not None:
                    read_status_out["status"] = term
                # #8447: the real read path records the truncation verdict on
                # EVERY return path, so a faithful fake does too — a mock that
                # stays silent here would be modelling the silent-subset bug.
                if _truncation_out is not None:
                    _truncation_out["truncated"] = False
                return [{"id": "p1", "content": "alpha", "pointKind": "statement"}]

            def close(self):
                pass

        monkeypatch.setattr(hosted_api, "_data_sdk", lambda org: _FakeSDK())
        monkeypatch.setattr(hosted_api, "_require_scope", lambda org, scope, name: None)
        return hosted_api

    def test_field_is_absent_by_default(self, monkeypatch):
        hosted_api = self._patch_route(monkeypatch, STATUS_AVAILABLE)
        monkeypatch.delenv("TORTOISE_READ_STATUS", raising=False)
        body = asyncio.run(hosted_api.search(q="alpha", limit=5, org={}))
        assert body == {"results": [{"id": "p1", "content": "alpha",
                                     "kind": "statement"}], "count": 1,
                        # #8447: `truncated` is NOT flag-gated, so it is
                        # present even here. That is the point — a marker that
                        # defaults off preserves the silent subset.
                        "truncated": False}
        assert "status" not in body  # byte-identical when off

    def test_field_rides_the_response_when_enabled(self, monkeypatch):
        hosted_api = self._patch_route(monkeypatch, STATUS_UNCONFIGURED)
        monkeypatch.setenv("TORTOISE_READ_STATUS", "1")
        body = asyncio.run(hosted_api.search(q="alpha", limit=5, org={}))
        assert body["status"] == STATUS_UNCONFIGURED
        assert body["count"] == 1
        assert body["results"]


class TestAStoreThatWillNotOpenKeepsTheDocumentedArms:
    """#10602 review P1: the CONSTRUCTION can now fail, so it must be mapped.

    ``attach_projection=True`` made `_data_sdk_offloaded` TOUCH the store
    (``Projection.__init__`` connects), where ``_data_sdk`` alone only resolves a
    name. The failure therefore happens on the line that builds the SDK — and a
    store that will not OPEN escaped from there as an unhandled Starlette 500,
    because both documented arms of the handler's own ``OVERRIDES:`` block sat
    either in ``tortoise_fts_query`` (never entered) or inside a ``try`` the
    failure now preceded.

    The recorded promise is the one under test, per flag state:

    * read-status (or residency) ON → ``status: degraded`` plus an INCOMPLETE
      empty, exactly what ``sdk.tortoise_fts_query``'s own ``_get_proj()`` arm
      emits for the same store;
    * both OFF → the route's own 500 ``"Search failed"``, byte for byte as
      before.

    RED on the pre-fix shape: the fake-store exception propagates out of
    ``search`` (the ``HTTPException``/degraded assertions never run).
    """

    def _patch_unopenable(self, monkeypatch):
        import tortoise.hosted_api as hosted_api

        closed: list[bool] = []

        class _UnopenableStoreSDK:
            def _get_proj(self):
                raise ConnectionError("the store at <fdb://x> will not open")

            def _tortoise_fts_query(self, *a, **kw):  # pragma: no cover
                raise AssertionError(
                    "the query ran against a store that never opened")

            def close(self):
                closed.append(True)

        monkeypatch.setattr(hosted_api, "_data_sdk",
                            lambda org: _UnopenableStoreSDK())
        monkeypatch.setattr(hosted_api, "_require_scope",
                            lambda org, scope, name: None)
        return hosted_api, closed

    def test_status_on_names_the_impairment_instead_of_escaping(
            self, monkeypatch):
        hosted_api, closed = self._patch_unopenable(monkeypatch)
        monkeypatch.setenv("TORTOISE_READ_STATUS", "1")
        body = asyncio.run(hosted_api.search(q="alpha", limit=5, org={}))
        assert body["status"] == STATUS_DEGRADED
        assert body["results"] == []
        assert body["count"] == 0
        # #8447: an UNREAD store is not a COMPLETE empty — the third state.
        assert body["truncated"] is True
        assert "total_available" not in body
        # the handle `_data_sdk` opened is released, not leaked
        assert closed == [True]

    def test_residency_only_still_names_the_impairment(self, monkeypatch):
        """§17.2: an absent marker over a bare empty is the silent-empty."""
        hosted_api, _closed = self._patch_unopenable(monkeypatch)
        monkeypatch.delenv("TORTOISE_READ_STATUS", raising=False)
        monkeypatch.setenv("TORTOISE_RESIDENCY", "1")
        body = asyncio.run(hosted_api.search(q="alpha", limit=5, org={}))
        assert body["status"] == STATUS_DEGRADED
        # the known-hot set was never read, so residency is ABSENT — never a
        # guessed `not-hot` for a store we could not reach.
        assert "residency" not in body

    def test_both_flags_off_keeps_the_documented_500(self, monkeypatch):
        hosted_api, closed = self._patch_unopenable(monkeypatch)
        monkeypatch.delenv("TORTOISE_READ_STATUS", raising=False)
        monkeypatch.delenv("TORTOISE_RESIDENCY", raising=False)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc:
            asyncio.run(hosted_api.search(q="alpha", limit=5, org={}))
        assert exc.value.status_code == 500
        assert exc.value.detail == "Search failed"
        assert closed == [True]

    def test_topic_summary_keeps_its_500_arm(self, monkeypatch):
        """Same ordering defect, same route shape, one documented outcome."""
        hosted_api, closed = self._patch_unopenable(monkeypatch)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc:
            asyncio.run(hosted_api.topic_summary(topic="t", org={}))
        assert exc.value.status_code == 500
        assert exc.value.detail == "Topic summary failed"
        assert closed == [True]

    def test_a_tenancy_fault_is_not_laundered_as_a_store_impairment(
            self, monkeypatch):
        """#10602 review P3: the arm must catch the OPEN's failure, not every failure.

        ``attach_projection=True`` bundles TWO things into one worker call:
        ``_data_sdk`` (the tenancy resolver) and ``sdk._get_proj()`` (the cold
        open). Only the second is a STORE condition. A blanket `except
        Exception` therefore served a fault in the resolver to the client as
        ``200 status: degraded`` with an incomplete empty — a diagnosis it was
        never given, byte-identical to a real outage and therefore unfalsifiable
        from the wire, and the mirror of the "an impairment is never reported as
        absence" rule every other arm here enforces.

        The recorded promise (the handler's ``OVERRIDES:`` block, and its twin at
        ``monitoring.py``) is that a domain error from ``_data_sdk`` itself
        propagates unchanged. RED before the fix: both routes answered the
        degraded / 500 shape instead of letting the fault out.
        """
        import tortoise.hosted_api as hosted_api

        class _TenancyFault(RuntimeError):
            pass

        def _boom(org):
            raise _TenancyFault("the tenancy resolver is broken")

        monkeypatch.setattr(hosted_api, "_data_sdk", _boom)
        monkeypatch.setattr(hosted_api, "_require_scope",
                            lambda org, scope, name: None)
        monkeypatch.setenv("TORTOISE_READ_STATUS", "1")
        with pytest.raises(_TenancyFault):
            asyncio.run(hosted_api.search(q="alpha", limit=5, org={}))
        monkeypatch.delenv("TORTOISE_READ_STATUS", raising=False)
        with pytest.raises(_TenancyFault):
            asyncio.run(hosted_api.topic_summary(topic="t", org={}))

    def test_a_construction_lane_capacity_refusal_is_not_a_store_500(
            self, monkeypatch):
        """A busy pool is not a broken store: the 503 must survive the new arm."""
        from fastapi import HTTPException as _HTTPException

        import tortoise.hosted_api as hosted_api

        async def _refuse(org, *, attach_projection=False):
            raise _HTTPException(
                status_code=503,
                detail={"error_code": "graph_unavailable",
                        "message": "graph lane refused"})

        monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _refuse)
        monkeypatch.setattr(hosted_api, "_require_scope",
                            lambda org, scope, name: None)
        for call in (lambda: hosted_api.search(q="alpha", limit=5, org={}),
                     lambda: hosted_api.topic_summary(topic="t", org={})):
            with pytest.raises(_HTTPException) as exc:
                asyncio.run(call())
            assert exc.value.status_code == 503
            assert exc.value.detail["error_code"] == "graph_unavailable"


# ---------------------------------------------------------------------------
# #6960: the test lane's cold-embedder budget
# ---------------------------------------------------------------------------
# conftest opts OUT of the background embedder warm-up (#7015), so the first
# `create_point` pays the cold load synchronously. The product default (90s) is
# a REQUEST-path trade; a pytest process has a 15m watchdog and ~5m of work, so
# it must wait rather than abandon a load that would have finished. On run
# 37723572956 six abandoned loads (90s block + 60s negative cache = a 150s cycle;
# 900/150 = 6) killed three shards at the watchdog and reddened `python-ci-gate`.

# The worst cold load this incident ACTUALLY OBSERVED. 50.5s is this box's idle-ish
# figure and is the WRONG anchor: it sits below the 90s budget that already failed,
# so a bound built on it does not bound the quantity that caused the incident. The
# two surviving observations from the hanging test are 204.64s and 133.55s; the
# runner cold-loads one model in THREE shards at once, so take the worst.
_WORST_OBSERVED_COLD_LOAD_S = 204.64


def _per_test_timeout_s() -> float:
    """The shard's pytest `--timeout=`, READ from the workflow, not restated.

    This test exists because 300 == 300 was the original defect: the embedder
    budget and pytest-timeout expired together. A hardcoded copy would silently
    stop enforcing the moment the workflow's value moves, which is the exact
    drift it is here to catch.

    Scoped to actual pytest invocations, and read from LOGICAL lines: the workflow
    wraps long commands with a trailing backslash, so a `--timeout=` can sit on a
    continuation line that never mentions pytest — `python-ci.yml`'s D14 pytest invocation is exactly
    that shape and was invisible to a physical-line scan. Comments are stripped
    too, because the prose in this file discusses `--timeout=90`, and a comment
    must not be able to move a budget guard in either direction.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    vals: list[float] = []
    # EVERY workflow, not just python-ci.yml: conftest.py is shared, so another
    # lane's timer can be the one that pre-empts this budget.
    for path in sorted((root / ".github/workflows").glob("*.yml")):
        logical = re.sub(r"\\\n\s*", " ", path.read_text()).splitlines()
        code = [re.split(r"(?:^|\s)#", ln, maxsplit=1)[0] for ln in logical]
        for ln in code:
            if "pytest" not in ln:
                continue
            # both spellings of the same timer: `--timeout=N` / `--timeout N`,
            # and pytest's ini-equivalent `-o timeout=N`.
            vals.extend(float(v) for v in re.findall(
                r"--timeout[=\s]+(\d+(?:\.\d+)?)\b", ln))
            vals.extend(float(v) for v in re.findall(
                r"-o\s+timeout[=\s]+(\d+(?:\.\d+)?)\b", ln))
    assert vals, ("no pytest invocation in .github/workflows carries a per-test "
                  "--timeout; it moved or was renamed")
    return min(vals)


def test_the_test_lane_budgets_the_cold_embedder_load_between_two_bounds():
    """Both directions, because either extreme is a real failure.

    TOO SMALL re-opens #6960: the load is abandoned, the in-flight work is thrown
    away, and the shard pays it again until the watchdog kills it. TOO LARGE and
    this budget never fires first — pytest's per-test timeout takes the test
    instead, which is the same abandonment one layer up.
    """
    from tortoise.embeddings import EmbeddingModel

    budget = EmbeddingModel._LOAD_TIMEOUT_S
    per_test = _per_test_timeout_s()
    # A MARGIN, not merely "above": 204.64 is the worst load OBSERVED and the
    # distribution's tail is unbounded, so a budget of 205 would pass a bare `>`
    # while being rejected by this very change's own reasoning. The margin is the
    # one the budget was chosen for.
    assert budget >= _WORST_OBSERVED_COLD_LOAD_S * 1.25, (
        f"a {budget}s budget leaves under 1.25x over the worst cold load this "
        f"incident observed ({_WORST_OBSERVED_COLD_LOAD_S}s) — an unobserved "
        f"slower load would be abandoned mid-flight (#6960)"
    )
    assert budget < per_test, (
        f"a {budget}s budget does not fire before the shard's per-test "
        f"--timeout={per_test}s, so pytest-timeout abandons the test at the same "
        f"instant the embedder would have reported the load (#6960)"
    )


def test_the_test_lane_never_out_budgets_the_hosted_prewarm():
    """One-way on purpose. Both lanes run the same cold torch import, so this lane
    must not be MORE patient than the hosted pre-warm — but the hosted value may
    legitimately grow (its own comment calls 300 a small-machine number), and an
    equality assertion would then be unsatisfiable against the per-test bound
    above. The call is located in the AST and bound to `EmbeddingModel`, so only a
    real pre-warm call counts: a comment quoting it, a string, a named constant, or
    an unrelated `x.get(load_timeout=...)` must not be able to satisfy a budget
    guard. An int literal is accepted deliberately — `300` and `300.0` are the same
    budget, and rejecting the int would fail on a cosmetic edit rather than a real
    drift.

    ⛔ #13674 CHANGED THE SHAPE THIS PINS, DELIBERATELY: the hosted pre-warm no
    longer passes a numeric ``load_timeout=`` at all. It used to pass a 300.0
    literal beside a 90.0 product default, so TWO declared bounds described one
    load and the timeout log named the wrong one. With the override gone the
    pre-warm inherits ``EmbeddingModel._LOAD_TIMEOUT_S`` itself, so "this lane
    does not out-budget the pre-warm" holds BY CONSTRUCTION. This test keeps its
    teeth for the shape that can still drift — an explicit override reappearing
    at a LOWER value — and asserts the no-override shape against the PRODUCT
    default read from a fresh interpreter, not this lane's raised override.
    """
    import ast
    import subprocess as _subprocess
    import sys as _sys
    from pathlib import Path

    from tortoise.embeddings import EmbeddingModel

    tree = ast.parse((Path(__file__).resolve().parent.parent
                      / "tortoise/hosted_api.py").read_text())
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "EmbeddingModel"
    ]
    assert calls, "the hosted pre-warm's load budget moved or was renamed"
    hosted = [
        float(kw.value.value)
        for node in calls
        for kw in node.keywords
        if kw.arg == "load_timeout"
        and isinstance(kw.value, ast.Constant)
        and isinstance(kw.value.value, (int, float))
        and not isinstance(kw.value.value, bool)
    ]
    if hosted:
        # MIN, not max: the invariant is that this lane does not out-budget the
        # pre-warm. Taking the max would let a second, more patient call site
        # mask the real pre-warm being lowered — the drift this guard catches.
        assert min(hosted) >= EmbeddingModel._LOAD_TIMEOUT_S, (
            f"this lane waits {EmbeddingModel._LOAD_TIMEOUT_S}s but a hosted "
            f"pre-warm waits only {min(hosted)}s for the same cold import"
        )
        return
    # The ONE-bound shape (#13674): no override, so the pre-warm applies the
    # PRODUCT default. Read that default from a fresh interpreter — this process
    # carries `tests/conftest.py`'s raised test-lane override (#6960), which the
    # server never sees.
    probe = _subprocess.run(
        [_sys.executable, "-c",
         "from tortoise.embeddings import EmbeddingModel as E\n"
         "print(float(E._LOAD_TIMEOUT_S))"],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True, text=True, timeout=120)
    assert probe.returncode == 0, (
        f"could not read the product's default load bound: {probe.stderr[-500:]}")
    product_default = float(probe.stdout.strip().splitlines()[-1])
    assert product_default >= EmbeddingModel._LOAD_TIMEOUT_S, (
        f"the hosted pre-warm applies the product default {product_default}s "
        f"while this lane waits {EmbeddingModel._LOAD_TIMEOUT_S}s for the same "
        f"cold import"
    )
