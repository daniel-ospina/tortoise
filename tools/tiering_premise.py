"""Measure retrieval sufficiency on the frozen #10464 questions.

With Docker, the embeddings extra and the pinned BGE model cached, run
uv run python tools/tiering_premise.py --prereg main \
    --out docs/evidence/5009-premise/report.json

`--prereg` is a git ref holding the frozen registration: the original
registration commit while its branch exists, `main` after this lands, and the
checkout itself when no ref resolves. See the registration for scope,
denominators, rubric and refusal conditions.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/tiering_premise.py requires Python >= 3.12 (got {sys.version_info[0]}."
        f"{sys.version_info[1]}) — run it as `uv run python tools/tiering_premise.py`"
    )

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
REGISTRATION = "ca95afa746df4961d580bd2c730af02104da161f"
# The registration commit is a lane commit, and this repo squash-merges onto main
# with the source branch deleted (#11057): that SHA never becomes an ancestor of
# main, so it stops resolving for every later clone. These two fingerprints are
# the anchor that survives landing — a changed prerequisite or corpus refuses
# instead of silently measuring different rows.
PREREG_SHA256 = "b0b50f2734ed2d1be4b4cfba1e78b5296fb6a4793512bf1055892e033de084ea"
CORPUS_SHA256 = "cf6d32a32bbcbce4f9e56592ef376aa3b74d03740e430bc9e50b39bfe86379f2"
ARMS = ("cheap", "deep")


def passages(path: str, raw: str) -> list[str]:
    if path.endswith(".md"):
        prose = re.sub(r"\A---\n.*?\n---\n", "", raw, flags=re.S)
        prose = re.sub(r"```.*?```", "", prose, flags=re.S)
        paragraphs = (" ".join(p.split()) for p in re.split(r"\n\s*\n", prose))
        return [p for p in paragraphs if len(p) > 65]
    fixture = json.loads(raw)
    if "turns" in fixture:
        return [t["content"] for t in fixture["turns"] if t["role"] == "user"]
    return [
        f"{date} {t['content']}"
        for date, turns in zip(fixture["haystack_dates"], fixture["haystack_sessions"], strict=True)
        for t in turns if t["role"] == "user"
    ]


def _resolvable(ref: str) -> bool:
    """Whether `ref` names a commit here, bounded.

    A missing object in this partial clone triggers a lazy fetch of the remote,
    which can hang; a dead lane SHA must fail fast into the checkout fallback.
    """
    if not re.fullmatch(r"[0-9a-f]{7,40}|[\w./-]{1,120}", ref):
        return False
    try:
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=ROOT, capture_output=True, timeout=10, check=True,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return True


def _frozen(ref: str | None, path: str) -> str:
    """Read a registered source from `ref`, or from the checkout when it is gone.

    After the squash merge the registration commit no longer resolves, and the
    fingerprints below still pin every row and the question list.
    """
    if ref:
        try:
            return subprocess.check_output(
                ["git", "show", f"{ref}:{path}"], cwd=ROOT, text=True,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"{path} is not in {ref}") from exc
    return (ROOT / path).read_text()


def corpus(prereg: str):
    ref = prereg if _resolvable(prereg) else None
    spec = json.loads(_frozen(ref, "docs/evidence/5009-premise/prereg.json"))
    fingerprint = hashlib.sha256(
        json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if fingerprint != PREREG_SHA256:
        raise ValueError("Expected the frozen preregistration")

    def read(path):
        return _frozen(ref, path)

    rows = {}
    for key, path in spec["sources"].items():
        for i, passage in enumerate(passages(path, read(path)), 1):
            rows[f"{key}:{i}"] = passage

    questions = []
    for question, *targets in spec["questions"]:
        gold = []
        for target in targets:
            key, anchor = target.split(":", 1)
            if spec["sources"][key].endswith(".md"):
                (target,) = (k for k, v in rows.items() if k.startswith(key + ":") and anchor in v)
            if target not in rows or target in gold:
                raise ValueError(target)
            gold.append(target)
        if not gold:
            raise ValueError(question)
        questions.append((question, gold))
    if len({q for q, _ in questions}) != len(questions) or len(questions) < 24:
        raise ValueError("Expected at least 24 distinct questions")
    payload = json.dumps([rows, questions], sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(payload).hexdigest()
    if digest != CORPUS_SHA256:
        raise ValueError("Corpus differs from the frozen registration")
    return rows, questions, digest


def healthy(status, trace):
    from tortoise.exceptions import HybridReadUnavailableError
    from tortoise.search_engine import require_hybrid_read

    if status.get("status") not in {"available", "empty"} or status.get("retrieval") != "hybrid":
        return False
    if not trace or any(
        not isinstance(e, dict) or not e.get("reason") or not e.get("leg")
        or e.get("degraded") is not False or type(e.get("ran")) is not bool
        or (e["leg"] == "fallback" and e.get("count"))
        for e in trace
    ):
        return False
    try:
        require_hybrid_read(trace)
    except HybridReadUnavailableError:
        return False
    return {"fts", "vector"} <= {e["leg"] for e in trace if e["ran"]}


def score(hits, rows, gold, status, trace):
    if not healthy(status, trace):
        return {"outcome": "UNSCOREABLE"}
    found = {h["id"] for h in hits if h.get("id") in gold and h.get("content") == rows[h["id"]]}
    return {"outcome": "SUFFICIENT" if found == set(gold) else "INSUFFICIENT",
            "found": sorted(found)}


def read_answer(sdk, model, arm, question, rows, gold):
    trace, status = [], {}
    search = sdk._tortoise_fts_query

    def traced(*args, **kwargs):
        # The SDK owns separate sinks on recursive reads and propagates
        # operational failures into the outer trace itself.
        kwargs.setdefault("leg_trace", trace)
        kwargs.setdefault("read_status_out", status)
        return search(*args, **kwargs)

    # Observe the shipped door without duplicating its defaults or routing logic.
    with patch.object(sdk, "_tortoise_fts_query", traced), patch.object(
        model, "encode", wraps=model.encode
    ) as encode:
        start = time.perf_counter()
        hits = sdk.search_knowledge(question, **({"limit": 40} if arm == "deep" else {}))
        elapsed = (time.perf_counter() - start) * 1000
    return {
        **score(hits, rows, gold, status, trace),
        "ms": round(elapsed, 3), "encode_calls": encode.call_count,
        "bytes": sum(len(h["content"].encode()) for h in hits),
        "ids": [h["id"] for h in hits], "status": status, "leg_trace": trace,
    }


def verdict(total, unknown, failures, recovered):
    if 5 * unknown > total:
        return "REFUSED", "too many unscoreable pairs"
    if 4 * failures <= total:
        return "REFUTED", "cheap miss share at or below 25%"
    if 2 * recovered > failures:
        return "CONFIRMED", "depth alone recovers a majority of cheap misses"
    return "REFUSED", "depth alone does not recover a majority of cheap misses"


def summarize(pairs):
    valid = [p for p in pairs if all(p[a]["outcome"] != "UNSCOREABLE" for a in ARMS)]
    missed = [p for p in valid if p["cheap"]["outcome"] == "INSUFFICIENT"]
    recovered = sum(p["deep"]["outcome"] == "SUFFICIENT" for p in missed)
    n, u, f = len(pairs), len(pairs) - len(valid), len(missed)
    result, reason = verdict(n, u, f, recovered)
    summary = {
        "verdict": result, "reason": reason, "total": n, "scoreable": len(valid),
        "insufficient/total": f / n, "insufficient": f,
        "insufficient/scoreable": f / len(valid) if valid else None,
        "recoverable/insufficient": recovered / f if f else None, "recoverable": recovered,
        "unscoreable/total": u / n, "unscoreable": u,
    }
    required = sum(len(p["gold"]) for p in valid)
    for arm in ARMS:
        times = sorted(p[arm]["ms"] for p in pairs)
        correct = sum(p[arm]["outcome"] == "SUFFICIENT" for p in valid)
        found = sum(len(p[arm]["found"]) for p in valid)
        summary[arm] = {
            "sufficient": correct, "accuracy": correct / len(valid) if valid else None,
            "found": found, "required": required, "recall": found / required if required else None,
            "wall_ms": round(sum(times), 3), "median_ms": round(statistics.median(times), 4),
            "p95_ms": times[math.ceil(.95 * n) - 1],
            "encode_calls": sum(p[arm]["encode_calls"] for p in pairs),
            "generative_calls": 0, "bytes": sum(p[arm]["bytes"] for p in pairs),
        }
    return summary


def measure(sdk, rows, questions):
    from benchmarks.synthetic_corpus import seed_corpus, verify_indexes
    from tools.underscore_or_terms_12360 import wait_indexed
    from tortoise import embed_seam
    from tortoise.embeddings import EmbeddingModel, embedding_identity

    model = EmbeddingModel.get()
    if model is None or not embed_seam.encodes_in_process():
        raise RuntimeError("This measurement requires the local BGE encoder")
    proj = sdk._get_proj()
    vectors = model.encode(list(rows.values()))
    points = [
        dict(id=k, content=v, pointKind="statement", is_operator=False, status="live",
             posterior_alpha=2.0, posterior_beta=1.0, embedding=vec.tolist())
        for (k, v), vec in zip(rows.items(), vectors, strict=True)
    ]
    if seed_corpus(proj.g, points) != len(rows) or not all(verify_indexes(proj).values()):
        raise RuntimeError("Incomplete seed or missing retrieval index")
    count, _ = wait_indexed(proj, len(rows), label="Point")
    stored = proj.g.query("MATCH (p:Point) WHERE p.embedding IS NOT NULL RETURN p.id, p.content")
    if count != len(rows) or dict(stored.result_set) != rows:
        raise RuntimeError("Index population differs from the registered corpus")
    warm = read_answer(sdk, model, "cheap", "Tortoise graph", rows, [])
    if not all(any(e["leg"] == leg and e["count"] for e in warm["leg_trace"])
               for leg in ("fts", "vector")):
        raise RuntimeError("Warm read did not exercise both indexes")
    pairs = []
    for i, (q, gold) in enumerate(questions):
        pair = {"question": q, "gold": gold}
        for arm in (ARMS if i % 2 == 0 else ARMS[::-1]):
            pair[arm] = read_answer(sdk, model, arm, q, rows, gold)
        pairs.append(pair)
    return {"encoder": embedding_identity(), "summary": summarize(pairs), "pairs": pairs}


def main():
    from tools import test_lane
    from tortoise.sdk import TortoiseSDK

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prereg", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    rows, questions, digest = corpus(args.prereg)
    if test_lane.container_state(test_lane.lane_name()) != "absent":
        raise SystemExit("Requires an unused worktree test lane")
    _, port = test_lane.start()
    try:
        env = test_lane.lane_seam_env(port, "tiering_premise")
        with (
            patch.dict(os.environ, env),
            tempfile.TemporaryDirectory() as tmp,
            closing(TortoiseSDK(event_log_path=str(Path(tmp) / "events.jsonl"))) as sdk,
        ):
            report = measure(sdk, rows, questions)
    finally:
        test_lane.stop()
    report.update(prereg=REGISTRATION, corpus_sha256=digest, rows=len(rows), image=test_lane.IMAGE,
                  scope="Public fixture and document index only. Depth-only recovery. No reader.")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(digest, json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
