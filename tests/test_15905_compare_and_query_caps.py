"""#15905 (Slice 2) — kind-by-kind rebuild diffing + actionable query-cap errors.

Two surfaces, one coarse test file:

1. :func:`tortoise.record_reconcile.compare_by_kind` returns a deterministic
   per-label :class:`~tortoise.reconciliation.CompareResult` — parity on a clean
   rebuild (matching digests, 0 differing keys), and the exact label + digest
   mismatch + key on injected drift (missing / extra / mutated).
2. :func:`tortoise.search_engine.format_cap_error` and
   :class:`~tortoise.search_engine.QueryCapExceededError` name the exact cap,
   the numeric limit (plus the observed count when known) and the concrete
   narrowing hint, so a caller narrows instead of retrying blindly (#8447).
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from tortoise.reconciliation import ReconciliationUnavailable, label_digest
from tortoise.record_reconcile import compare_by_kind
from tortoise.search_engine import QueryCapExceededError, format_cap_error


class TestCompareByKind:
    """Kind-by-kind rebuild diffing: parity, and the exact drift coordinate."""

    def test_a_clean_rebuild_is_parity_with_matching_digests(self):
        record = {
            "Point": {
                "Point:p1": {"id": "p1", "content": "a", "status": "live"},
                "Point:p2": {"id": "p2", "content": "b"},
            },
            "Object": {"Object:acme": {"id": "acme", "name": "Acme"}},
        }
        cache = {
            label: {key: dict(props) for key, props in view.items()}
            for label, view in record.items()
        }
        result = compare_by_kind(record, cache)
        assert result.is_parity is True
        assert result.total_divergent == 0
        assert len(result.kinds) == 2
        for kind in result.kinds:
            assert kind.truth_count == kind.cache_count
            assert kind.truth_digest == kind.cache_digest
            assert kind.missing_in_cache == 0
            assert kind.extra_in_cache == 0
            assert kind.field_mismatches == 0
            assert kind.diff_keys == ()

    def test_a_missing_node_pinpoints_label_digest_and_key(self):
        record = {
            "Point": {
                "Point:p1": {"id": "p1", "content": "a"},
                "Point:p2": {"id": "p2", "content": "b"},
            },
        }
        cache = {"Point": {"Point:p1": {"id": "p1", "content": "a"}}}
        result = compare_by_kind(record, cache)
        assert result.is_parity is False
        assert result.total_divergent == 1
        (kind,) = result.kinds
        assert kind.label == "Point"
        assert kind.missing_in_cache == 1
        assert kind.extra_in_cache == 0
        assert kind.truth_digest != kind.cache_digest
        assert "Point:p2" in kind.diff_keys

    def test_an_extra_node_pinpoints_label_digest_and_key(self):
        record = {"Point": {"Point:p1": {"id": "p1", "content": "a"}}}
        cache = {
            "Point": {
                "Point:p1": {"id": "p1", "content": "a"},
                "Point:p2": {"id": "p2", "content": "b"},
            },
        }
        result = compare_by_kind(record, cache)
        assert result.is_parity is False
        (kind,) = result.kinds
        assert kind.label == "Point"
        assert kind.extra_in_cache == 1
        assert kind.missing_in_cache == 0
        assert kind.truth_digest != kind.cache_digest
        assert "Point:p2" in kind.diff_keys

    def test_a_mutated_node_pinpoints_label_digest_and_key(self):
        record = {"Point": {"Point:p1": {"id": "p1", "content": "new"}}}
        cache = {"Point": {"Point:p1": {"id": "p1", "content": "old"}}}
        result = compare_by_kind(record, cache)
        assert result.is_parity is False
        (kind,) = result.kinds
        assert kind.label == "Point"
        assert kind.field_mismatches == 1
        assert kind.missing_in_cache == 0
        assert kind.extra_in_cache == 0
        assert kind.truth_digest != kind.cache_digest
        assert "Point:p1" in kind.diff_keys

    def test_a_label_on_one_side_only_is_a_full_divergence(self):
        record = {"Point": {"Point:p1": {"content": "a"}}}
        result = compare_by_kind(record, {})
        assert result.is_parity is False
        (kind,) = result.kinds
        assert kind.label == "Point"
        assert kind.truth_count == 1
        assert kind.cache_count == 0
        assert kind.missing_in_cache == 1

    def test_the_digest_is_order_independent(self):
        # Two TOP-LEVEL keys inserted in opposite scan orders, so this exercises
        # `label_digest`'s own `sorted(view, key=str)` (one key exercised
        # nothing) as well as `_canonical`'s nested dict/set order.
        a = {"p1": {"m": {"x": 1, "y": 2}, "s": {"a", "b"}},
             "p2": {"content": "b"}}
        b = {"p2": {"content": "b"},
             "p1": {"m": {"y": 2, "x": 1}, "s": {"b", "a"}}}
        assert list(a) != list(b)
        assert label_digest(a) == label_digest(b)
        assert label_digest(a) != label_digest({"p1": {"m": {"x": 1, "y": 3}}})

    def test_the_result_is_frozen_and_json_safe(self):
        import dataclasses

        result = compare_by_kind({"Point": {"Point:p1": {"content": "a"}}},
                                 {"Point": {"Point:p1": {"content": "a"}}})
        with pytest.raises(dataclasses.FrozenInstanceError):
            result.total_divergent = 7  # type: ignore[misc]
        payload = result.as_dict()
        assert payload["is_parity"] is True
        assert payload["kinds"][0]["label"] == "Point"
        assert isinstance(payload["kinds"][0]["diff_keys"], list)
        assert json.loads(json.dumps(payload)) == payload
        assert "PARITY" in result.render()

    def test_nothing_compared_is_not_parity(self):
        """An empty record and empty cache agree vacuously — fail closed."""
        result = compare_by_kind({}, {})
        assert result.checked == 0
        assert result.is_parity is False
        payload = result.as_dict()
        assert payload["checked"] == 0
        assert payload["is_parity"] is False
        assert "nothing compared" in result.render()

        labelled = compare_by_kind({"Point": {}}, {"Point": {}})
        assert labelled.checked == 0
        assert labelled.is_parity is False
        assert "UNANSWERABLE" in labelled.render()

    def test_not_hot_is_carried_and_does_not_hide_declaration_exclusions(self):
        result = compare_by_kind(
            {"Point": {"Point:p1": {"content": "a"}}},
            {"Point": {"Point:p1": {"content": "a"}}},
            not_hot=1)
        assert result.is_parity is True
        assert result.not_hot == 1
        assert result.as_dict()["not_hot"] == 1
        assert "not_hot=1" in result.render()

    def test_placeholder_property_maps_refuse_instead_of_reporting_parity(self):
        """A vacuous comparison is UNKNOWN, not parity (#8609).

        ``compare_by_kind`` is exported in ``record_reconcile.__all__``, so it
        must fail closed like ``reconcile_record_and_cache`` when every property
        map on a non-empty side is empty: ``reconcile_views`` alone returns
        ``checked=1, divergent=0`` and would read as parity.
        """
        with pytest.raises(ReconciliationUnavailable) as excinfo:
            compare_by_kind(
                {"Point": {"Point:p1": {}}},
                {"Point": {"Point:p1": {}}})
        message = str(excinfo.value)
        assert "EMPTY property maps" in message
        assert "Point" in message

        # One-sided placeholder maps must refuse too (the missing label side is
        # empty and therefore not itself a vacuous view).
        with pytest.raises(ReconciliationUnavailable):
            compare_by_kind({"Point": {"Point:p1": {}}}, {})
        with pytest.raises(ReconciliationUnavailable):
            compare_by_kind({}, {"Point": {"Point:p1": {}}})

    def test_compare_by_kind_respects_the_sample_limit(self):
        record = {f"Point:p{i}": {"id": f"p{i}", "x": i} for i in range(50)}
        result = compare_by_kind({"Point": record}, {}, sample_limit=5)
        (kind,) = result.kinds
        assert kind.missing_in_cache == 50          # the count is exact
        assert len(kind.diff_keys) == 5             # the sample is bounded


class TestCapErrorMessages:
    """The cap-refusal message names the exact cap, limit and narrowing hint."""

    def test_a_timeout_refusal_names_cap_limit_observed_and_hint(self):
        msg = format_cap_error(
            "timeout_ms", 500, observed="1234ms",
            hint="narrow the query/kind/scope or raise timeout_ms")
        assert "timeout_ms=500" in msg
        assert "1234ms" in msg
        assert "narrow" in msg

    def test_a_limit_refusal_names_cap_limit_and_pagination_hint(self):
        msg = format_cap_error("limit", 20, hint="lower limit or paginate")
        assert "limit=20" in msg
        assert "paginate" in msg

    def test_a_scan_cap_refusal_names_cap_and_hint(self):
        # The corpus probe only knows ``> cap``, not the label's population, so
        # the message must not report the probe row as an observed population.
        msg = format_cap_error(
            "corpus_cap", 20000,
            hint="narrow the kind/query scope or raise DEFAULT_BM25_CORPUS_CAP")
        assert "corpus_cap=20000" in msg
        assert "observed" not in msg
        assert "narrow" in msg

    def test_no_observed_value_is_omitted(self):
        msg = format_cap_error("limit", 20)
        assert "observed" not in msg
        assert msg == "query cap exceeded: limit=20"

    def test_query_cap_exceeded_error_carries_the_same_message(self):
        hint = "lower limit or paginate"
        err = QueryCapExceededError("limit", 20, hint=hint)
        assert str(err) == format_cap_error("limit", 20, hint=hint)
        assert err.cap_name == "limit"
        assert err.limit_value == 20
        assert err.observed is None
        assert err.hint == hint

    def test_query_cap_exceeded_error_is_a_value_error(self):
        err = QueryCapExceededError("limit", 10000, observed=10001,
                                    hint="limit must be 1-10000")
        assert isinstance(err, ValueError)
        with pytest.raises(ValueError) as excinfo:
            raise QueryCapExceededError("timeout_ms", 500, observed="900ms",
                                        hint="narrow the query")
        assert "timeout_ms=500" in str(excinfo.value)

    @staticmethod
    def _graph(rows):
        class _Result:
            def __init__(self, result_set):
                self.result_set = result_set

        class _Graph:
            def __init__(self):
                self.calls = []

            def query(self, cypher, params=None, timeout=None):
                self.calls.append((cypher, params, timeout))
                return _Result(rows)

        return _Graph()

    def test_the_sdk_limit_refusal_raises_the_cap_error(self):
        """The public error is actually raised by a production refusal path."""
        from tortoise.sdk import TortoiseSDK

        sdk = TortoiseSDK()
        with pytest.raises(QueryCapExceededError) as excinfo:
            sdk._tortoise_fts_query("test", limit=10001)
        err = excinfo.value
        assert err.cap_name == "limit"
        assert err.limit_value == 10000
        assert err.observed == 10001
        assert "limit=10000" in str(err)
        assert "limit must be 1-10000" in str(err)
        with pytest.raises(QueryCapExceededError):
            sdk._tortoise_fts_query("test", limit=0)
        with pytest.raises(QueryCapExceededError):
            sdk._recall_state(kind="statement", limit=10001)
        with pytest.raises(QueryCapExceededError):
            sdk._recall_gaps(kind="statement", limit=10001)


class TestCapWarnings:
    """The post-hoc warning sites format through ``format_cap_error`` too.

    The public exception is unit-tested above, but the production log lines are
    the only observable on the post-hoc paths that keep their recorded
    log-and-continue/decline contracts. In particular the #15905 corpus-cap
    warning must NOT report the over-fetched probe row (``cap + 1`` rows) as an
    observed population — the leg only knows ``> cap``, not the label's count.
    """

    @staticmethod
    def _graph(rows):
        return TestCapErrorMessages._graph(rows)

    def test_the_corpus_cap_warning_names_the_cap_and_not_a_probe_population(
            self, caplog):
        import tortoise.search_engine as search_engine

        search_engine.reset_circuit_breakers()
        # Two rows returned for `cap + 1` probe against corpus_cap=1.
        graph = self._graph([
            ["p1", "release", None, "", None, None],
            ["p2", "release", None, "", None, None],
        ])
        caplog.set_level(logging.WARNING, logger="tortoise.search_engine")
        rows = search_engine.run_bm25_query(
            graph, "release", entity_type="point", limit=5,
            corpus_cap=1, meter=False)

        assert rows == []
        # The probe deliberately asks for one row over the cap.
        from tortoise.projection.entities import PUBLISHABLE_PAYLOAD_LABELS

        assert graph.calls[0][1] == {
            "cap": 2,
            # #16965 / #3998: the Point BM25 corpus is graded by labels(n).
            "publishable_labels": sorted(PUBLISHABLE_PAYLOAD_LABELS),
        }
        messages = [r.getMessage() for r in caplog.records
                    if r.name == "tortoise.search_engine"
                    and "corpus_cap" in r.getMessage()]
        assert len(messages) == 1, caplog.records
        msg = messages[0]
        assert "query cap exceeded: corpus_cap=1" in msg
        assert "observed" not in msg, (
            "the over-fetched probe row (2) is not the label's population: "
            f"{msg}")
        assert "declined" in msg and "narrow" in msg

    def test_the_timeout_warning_names_cap_limit_observed_and_hint(
            self, monkeypatch, caplog):
        import tortoise.search_engine as search_engine

        search_engine.reset_circuit_breakers()
        graph = self._graph([
            ["p1", "release", None, "", None, None],
        ])
        ticks = iter([0.0, 1.0])  # start then elapsed -> 1000 ms
        monkeypatch.setattr(
            search_engine, "time", SimpleNamespace(monotonic=ticks.__next__))
        caplog.set_level(logging.WARNING, logger="tortoise.search_engine")
        rows = search_engine.run_bm25_query(
            graph, "release", entity_type="point", limit=5,
            timeout_ms=500, corpus_cap=100, meter=False)

        assert rows, "the post-hoc timeout path keeps its rows (#561)"
        messages = [r.getMessage() for r in caplog.records
                    if r.name == "tortoise.search_engine"
                    and "timeout_ms" in r.getMessage()]
        assert len(messages) == 1, caplog.records
        msg = messages[0]
        assert "timeout_ms=500" in msg
        assert "observed=1000ms" in msg
        assert "narrow" in msg
