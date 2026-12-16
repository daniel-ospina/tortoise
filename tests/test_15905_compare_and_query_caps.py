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

import pytest

from tortoise.reconciliation import label_digest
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
        a = {"p1": {"m": {"x": 1, "y": 2}, "s": {"a", "b"}}}
        b = {"p1": {"m": {"y": 2, "x": 1}, "s": {"b", "a"}}}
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

    def test_a_scan_cap_refusal_names_cap_observed_and_hint(self):
        msg = format_cap_error(
            "corpus_cap", 20000, observed=20001,
            hint="narrow the kind/query scope or raise DEFAULT_BM25_CORPUS_CAP")
        assert "corpus_cap=20000" in msg
        assert "20001" in msg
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

    def test_query_cap_exceeded_error_is_a_runtime_error(self):
        err = QueryCapExceededError("timeout_ms", 500, observed="900ms",
                                    hint="narrow the query")
        assert isinstance(err, RuntimeError)
        with pytest.raises(QueryCapExceededError) as excinfo:
            raise QueryCapExceededError("timeout_ms", 500, observed="900ms",
                                        hint="narrow the query")
        assert "timeout_ms=500" in str(excinfo.value)
