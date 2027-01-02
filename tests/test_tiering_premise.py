"""Exercise the answer boundary and the paired decision, independent of Docker."""
from __future__ import annotations

import pytest

from tools.tiering_premise import CORPUS_SHA256, corpus, score, summarize, verdict

ROWS = {"a": "The owner is Jo.", "b": "The budget is $60.", "c": "The budget was $60."}
HITS = [{"id": k, "content": v} for k, v in ROWS.items()]
STATUS = {"status": "available", "retrieval": "hybrid"}
TRACE = [
    dict(leg=leg, ran=True, reason="ok", degraded=False, count=3)
    for leg in ("fts", "vector")
]


def answer(hits, trace=TRACE, status=STATUS):
    return score(hits, ROWS, ["a", "b"], status, trace) | {"ms": 2, "bytes": 10, "encode_calls": 1}


def test_answer_requires_all_source_rows_with_intact_text():
    assert answer(HITS)["outcome"] == "SUFFICIENT"
    for weak in ([], HITS[::2], [HITS[0]] * 2, [HITS[0], dict(HITS[1], content="Wrong")],
                 [HITS[0], dict(HITS[1], id="c")]):
        assert answer(weak)["outcome"] == "INSUFFICIENT"


def test_missing_or_degraded_evidence_never_becomes_a_quality_vote():
    for trace in ([], TRACE[:1], TRACE[1:], [*TRACE, dict(TRACE[0], degraded=True)],
                  [*TRACE, dict(TRACE[1], ran=False, degraded=True)],
                  [*TRACE, dict(TRACE[0], leg="fallback")], [*TRACE, dict(TRACE[0], reason=None)],
                  [*TRACE, dict(TRACE[0], ran="yes")]):
        assert answer(HITS, trace)["outcome"] == "UNSCOREABLE"
        assert answer([], trace)["outcome"] == "UNSCOREABLE"
    for status in (dict(STATUS, status="degraded"), dict(STATUS, retrieval="vector_only"),
                   {"status": "available"}):
        assert answer(HITS, status=status)["outcome"] == "UNSCOREABLE"
    assert answer(HITS, status={"status": "empty", "retrieval": "hybrid"})["outcome"] == "SUFFICIENT"


def test_paired_counts_exclude_unknowns_but_price_both_arms():
    strong, partial, unknown = answer(HITS), answer(HITS[:1]), answer([], [])
    pairs = [
        {"gold": ["a", "b"], "cheap": a, "deep": b}
        for a, b in [(strong, strong), (partial, strong), (partial, partial),
                     (partial, unknown), (unknown, strong)]
    ]
    s = summarize(pairs)
    assert s["verdict"] == "REFUSED"
    assert s["insufficient/total"] == s["unscoreable/total"] == 2 / 5
    assert s["recoverable/insufficient"] == 1 / 2
    assert (s["cheap"]["accuracy"], s["deep"]["accuracy"]) == (1 / 3, 2 / 3)
    assert (s["cheap"]["recall"], s["deep"]["recall"]) == (4 / 6, 5 / 6)
    assert s["cheap"]["wall_ms"] == 10 and s["deep"]["encode_calls"] == 5
    refused = summarize(pairs[-2:])
    assert refused["cheap"]["accuracy"] is refused["recoverable/insufficient"] is None


@pytest.mark.parametrize(("unknown", "failed", "saved", "expected"), [
    (5, 7, 7, "REFUTED"), (6, 8, 5, "CONFIRMED"), (7, 8, 8, "REFUSED"),
    (0, 8, 4, "REFUSED"), (0, 0, 0, "REFUTED"),
])
def test_strict_decision_bars(unknown, failed, saved, expected):
    assert verdict(30, unknown, failed, saved)[0] == expected
    assert verdict(32, 0, 8, 8)[0] == "REFUTED"


def test_the_frozen_registration_survives_live_source_edits(tmp_path, monkeypatch):
    import json
    import shutil

    from tools import tiering_premise

    evidence = "docs/evidence/5009-premise"
    snapshot = tmp_path / evidence
    snapshot.mkdir(parents=True)
    for name in ("prereg.json", "rows.json"):
        shutil.copyfile(tiering_premise.ROOT / evidence / name, snapshot / name)

    prereg = snapshot / "prereg.json"
    spec = json.loads(prereg.read_text())
    for path in spec["sources"].values():
        live = tmp_path / path
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text("updated documentation" if live.suffix == ".md" else '{"turns": []}')

    # No Git history, including the original lane and squash commits.
    monkeypatch.setattr(tiering_premise, "ROOT", tmp_path)
    monkeypatch.setattr(tiering_premise, "_resolvable", lambda ref: False)
    rows, questions, digest = corpus(tiering_premise.REGISTRATION)
    assert digest == CORPUS_SHA256 and len(rows) == 401 and len(questions) == 32

    prereg.write_text(json.dumps(spec | {"bars": "weakened"}))
    with pytest.raises(ValueError, match="frozen preregistration"):
        corpus(tiering_premise.REGISTRATION)
    prereg.write_text(json.dumps(spec))

    for key in ("packs:1", "residence:1"):
        (snapshot / "rows.json").write_text(json.dumps(rows | {key: rows[key] + " extra"}))
        with pytest.raises(ValueError, match="Corpus differs"):
            corpus(tiering_premise.REGISTRATION)


def test_the_preregistered_question_floor_is_enforced(monkeypatch):
    import hashlib
    import json

    from tools import tiering_premise

    frozen = tiering_premise._frozen
    monkeypatch.setattr(tiering_premise, "_resolvable", lambda ref: False)

    def spec_edited(change):
        def read(ref, name):
            text = frozen(ref, name)
            if name == "docs/evidence/5009-premise/prereg.json":
                spec = json.loads(text)
                spec["questions"] = change(spec["questions"])
                text = json.dumps(spec)
            return text
        return read

    for questions in (lambda q: q[:23], lambda q: [*q[:23], q[0]]):
        monkeypatch.setattr(tiering_premise, "_frozen", spec_edited(questions))
        spec = json.loads(tiering_premise._frozen(None, "docs/evidence/5009-premise/prereg.json"))
        monkeypatch.setattr(tiering_premise, "PREREG_SHA256", hashlib.sha256(
            json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
        with pytest.raises(ValueError, match="at least 24 distinct questions"):
            corpus("f" * 40)


def test_public_search_keeps_nested_trace_separate_and_propagates_real_failure():
    from tools.tiering_premise import read_answer

    class Search:
        def search_knowledge(self, question, limit=10):
            return self._tortoise_fts_query(question, limit=limit)

        def _tortoise_fts_query(self, question, *, leg_trace, read_status_out, limit):
            if question == "nested":
                leg_trace.append(dict(TRACE[1], reason="no_embeddings", degraded=True))
                read_status_out["status"] = "degraded"
                return []
            self._tortoise_fts_query("nested", leg_trace=[], read_status_out={}, limit=limit)
            leg_trace.extend(TRACE)
            read_status_out.update(STATUS)
            if question == "failed":
                leg_trace.append(dict(TRACE[0], leg="decision_event", degraded=True))
            return HITS if limit > 10 else HITS[:1]

    from unittest.mock import Mock

    sdk = Search()
    for arm, query, result in [
        ("cheap", "ok", "INSUFFICIENT"),
        ("deep", "ok", "SUFFICIENT"),
        ("deep", "failed", "UNSCOREABLE"),
    ]:
        assert read_answer(sdk, Mock(), arm, query, ROWS, ["a", "b"])["outcome"] == result
