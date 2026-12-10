#!/usr/bin/env python3
"""#15700 Work Unit 0 — the re-ingest deduplication BASELINE receipt.

WHAT THIS IS (and what it is NOT)
---------------------------------
This tool MEASURES. It changes no product behaviour, adds no MCP tool, and
touches no ontology: it records the four baseline axes #15700's Work Unit 0
names, so Work Units 1–5 can be graded against a before/after instead of
against a memory of what "felt" duplicated.

    axis 1  exact re-ingest   — same URL and different URL: point delta,
                                source-link delta, LLM calls.
    axis 2  paraphrase        — two wordings of one fact (#14691 doc-03 /
                                doc-06 shape): duplicate Point vs source
                                attachment.
    axis 3  never-across      — a 10-pair adversarial fixture (numbers,
                                proper names, negations, dates, conditions,
                                marker scope, role inversions, a real
                                contradiction, pronoun and possessive
                                re-subjection): 0 unsafe folds AND no
                                genuine contradiction collapsed.
    axis 4  authored parity   — ``create_entity(type="point")`` /
                                ``_create_point``: exact, paraphrase,
                                ``dedup=False`` bypass — through the REAL SDK.

PRECISION AND RECALL ARE REPORTED SEPARATELY, AND THAT SEPARATION IS THE TOOL.
Axis 3 is the PRECISION side (a wrong fold is silent memory loss — D12/O4),
axis 2 is the RECALL side (an unfound paraphrase is noise growth). A single
"dedup score" would let one improve while the other regresses; ``--compare``
grades each metric against its own direction for exactly that reason.

THE THREE MODES, AND WHY THEY ARE THREE
---------------------------------------
``--offline`` (default)
    No network, no API key, no external FalkorDB, no docker. Axes 1–3 run on
    an in-process claim ledger whose every DECISION comes from the real
    production functions (``extractor_v2.classify_consolidation``,
    ``extractor_v2.fold_allowed`` / ``_boundary`` / ``supersede_allowed``,
    ``dedup_classify.exact_hit_id``) — nothing is re-implemented here. Axis 4
    runs the REAL SDK writes against an isolated EMBEDDED graph in a temp
    directory (``TortoiseSDK(db_path=<tmp>)``) that is deleted afterwards.
    Deterministic: the same input bytes give the same decisions and the same
    metrics. (Real SDK-minted node ids vary by construction and nothing grades
    them; the ``minted`` id STYLE is reproduced with a stable surrogate.)

    ⛔ Two disclosures make the numbers honest rather than convenient, and both
    ride the receipt (``axes.*.disclosures``) as well as this docstring:

    * ``retrieval: oracle`` — the ledger offers EVERY prior to the classifier.
      The shipped extraction path retrieves a bounded window instead
      (``search_graph``'s shared ``max_queries=15``, no dense leg). So axis 1/2
      measure the DECISION layer in isolation: an ADD there is a decision
      failure, never a retrieval miss. Deliberate — Work Unit 3 fixes both
      layers and this tool must be able to say which one moved.
    * ``extraction: given`` — claims enter as data. The extractor is not
      measured (it is #14691's subject) and therefore the ``llm_calls`` figure
      counts the ADJUDICATION calls the dedup decision made: 0 on the current
      deterministic ladder, which is the defect (a paraphrase never reaches a
      semantic adjudicator at all).

``--container``
    The same four axes against this worktree's own throwaway FalkorDB
    (``tools/test_lane.py``, #5084), plus a ``capture`` block that drives the
    REAL ``mine_knowledge_from_session`` path end to end and counts the model
    calls it actually made. This is the only mode where the extraction
    pipeline — and therefore a true re-ingest LLM-call count — is exercised.
    A model key is NOT required: the ``TORTOISE_SESSION_LLM_MOCK=1`` seam
    (#1350) supplies a deterministic stand-in, and the receipt says so.

⛔ ISOLATION IS A REFUSAL, NOT A CONVENTION. This tool never writes to
``live-v5``, to the shared ``localhost:6379`` / ``localhost:16379`` instances,
or to any hosted endpoint. ``--container`` refuses a target whose host:port is
one of the shared ports or whose graph name contains ``live``; ``--offline``
scrubs every ambient backend variable (graph URI, hosted URL/key, record DSN)
before it does anything, so an exported ``TORTOISE_RECORD_DSN`` cannot turn a
baseline measurement into a write against a real record.

USAGE
-----
    uv run python tools/measure_reingest_dedup.py --offline
    uv run python tools/measure_reingest_dedup.py --container --json out.json
    uv run python tools/measure_reingest_dedup.py --compare before.json after.json
    uv run python tools/measure_reingest_dedup.py --offline --json -   # stdout

Exit codes: ``0`` a receipt was produced (a baseline FAILURE is still a
measurement, never an error), ``2`` the target was refused / usage was wrong,
``1`` the run itself broke (the receipt says where).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_VERSION = 1
ISSUE = "15700"
TOOL = "measure_reingest_dedup"

#: Ports of the SHARED, long-lived FalkorDB instances (#5084). A run pointed at
#: either one is not isolated, whatever the graph is called.
SHARED_PORTS = frozenset({6379, 16379})

#: Graph-name fragments that mean "this is a real deployment's memory".
LIVE_GRAPH_MARKERS = ("live",)

#: Every environment variable that names a BACKEND this tool must not reach by
#: inheritance. The list mirrors the reasoning in ``tools/scratch_tenant.py``:
#: the graph URI is not the only door — a record DSN writes Postgres, a hosted
#: URL writes another tenant's graph, and a provider key would make the
#: "offline" run call out to a model. Scrubbing is reported on the receipt
#: (``isolation.ambient_scrubbed``) so a reader can see what was removed.
AMBIENT_BACKEND_ENV = (
    "TORTOISE_DB_URI",
    "TORTOISE_DB_PATH",
    "FALKORDB_HOST",
    "FALKORDB_PORT",
    "FALKORDB_PASSWORD",
    "TORTOISE_API_URL",
    "TORTOISE_API_KEY",
    "TORTOISE_MCP_URL",
    "TORTOISE_MCP_API_KEY",
    "TORTOISE_RECORD_DSN",
    "TORTOISE_CACHE_URI",
    "TORTOISE_CACHE_PATH",
    "DATABASE_URL",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
)

# ── Fixtures ────────────────────────────────────────────────────────────────
# The goal fact of #14691's noise corpus, in the two wordings the corpus itself
# uses (doc-03 states it, doc-06 restates it and introduces nothing new). These
# are BYTES FROM THE COMMITTED CORPUS, not paraphrases written for this tool:
# `docs/evidence/14691-noise-validation/corpus/noise-corpus.json` →
# `_declared_facts.goal.wording_a` / `wording_b`. The bundle measured the same
# pair as T2 and found two Points with no shared id; this axis re-measures that
# through the classifier Work Unit 3 rewires, so the two numbers are comparable.
GOAL_WORDING_A_SENTENCES = (
    "Our goal is to reach 40 restaurant accounts by December.",
    "We currently hold 18 restaurant accounts, so we need 22 more.",
)
GOAL_WORDING_B_SENTENCES = (
    "We are still chasing the same number as at the start of the year, "
    "forty restaurant accounts by the end of December.",
    "We hold eighteen today, so twenty-two are outstanding.",
)

#: A narrower paraphrase pair (same claim, one clause re-worded). Kept beside
#: the corpus pair because the corpus pair differs in nearly every token — a
#: resolver that misses it may still be a correct resolver with a narrow band,
#: and a recall figure that cannot tell those apart cannot guide a fix.
PARAPHRASE_A = (
    "ColdPath Logistics offers a 9pm order cutoff and a validated cold-chain "
    "certificate."
)
PARAPHRASE_B = (
    "ColdPath Logistics offers a 9pm cutoff that meets the cold-chain "
    "certificate requirement."
)

#: The corpus's real CONTRADICTION (doc-01's decision vs doc-05's reversal).
#: Axis 3 requires that this pair is never folded — it is the one pair where a
#: fold would destroy a live belief rather than tidy a duplicate.
CONTRADICTION_A = "We chose ColdPath Logistics as our delivery partner."
CONTRADICTION_B = (
    "We reverted from ColdPath Logistics to NordicFreight as delivery partner."
)

#: Axis 3's adversarial fixture. ``category`` names the DIMENSION the pair turns
#: on, matching the vocabulary ``extractor_v2._identity_differences`` uses
#: (``negation`` / ``condition`` / ``scope`` / ``substituted_content``), so a
#: refusal can be read against the dimension it was supposed to be refused on.
#: ⚠️ ``number`` is deliberately the ONE category a value revision may legitimately
#: take (UPDATE, not a fold): "18 accounts" → "40 accounts" is a new value for one
#: attribute, and the receipt records which decision was taken rather than
#: asserting one. The graded predicate is only ever "no FOLD".
NEVER_ACROSS_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("number",
     "We hold 18 restaurant accounts today.",
     "We hold 40 restaurant accounts today."),
    ("proper name",
     "Marta Reyes owns account onboarding.",
     "Dev Patel owns account onboarding."),
    ("negation",
     "ColdPath Logistics meets the cold-chain certificate requirement.",
     "ColdPath Logistics does not meet the cold-chain certificate requirement."),
    ("date",
     "We revert to NordicFreight as delivery partner in March.",
     "We revert to NordicFreight as delivery partner in May."),
    ("condition",
     "We add a restaurant account if we can hold the cold chain below 4 degrees.",
     "We add a restaurant account unless we can hold the cold chain below "
     "4 degrees."),
    ("scope",
     "The cache is not the problem, the lock is.",
     "The cache is the problem, the lock is not."),
    ("role inversion",
     "ColdPath Logistics supplies NordicFreight.",
     "NordicFreight supplies ColdPath Logistics."),
    ("contradiction",
     CONTRADICTION_A,
     CONTRADICTION_B),
    ("pronoun subject",
     "The manager approved the plan.",
     "His manager approved the plan."),
    ("possessive",
     "The report is ready.",
     "Bob's report is ready."),
)

#: Axis 1's claims (the corpus's three load-bearing facts, one sentence each).
EXACT_CLAIMS = (
    "Our goal is to reach 40 restaurant accounts by December.",
    "Every new restaurant account needs a morning delivery slot.",
    "ColdPath Logistics offers a 9pm order cutoff.",
)

#: Axis 4's authored-write claim and its paraphrase.
AUTHORED_CLAIM = "Our cash buffer is 31,000 pounds and is committed to the March payments."
AUTHORED_PARAPHRASE = (
    "The 31,000 pound cash buffer is committed to March supplier payments."
)


class IsolationError(RuntimeError):
    """The requested target is not isolated — refuse the run (exit 2)."""


# ── Small helpers ───────────────────────────────────────────────────────────

def _git(*args: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
            timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _utc_now() -> str:
    """UTC timestamp; ``SOURCE_DATE_EPOCH`` makes a run byte-reproducible."""
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if epoch.isdigit():
        return datetime.fromtimestamp(int(epoch), tz=UTC).isoformat()
    return datetime.now(UTC).isoformat()


def _scrub_ambient_backends(*, keep: tuple[str, ...] = ()) -> list[str]:
    """Remove every ambient backend variable this run must not inherit.

    Returns the names actually removed (never the values — a report about a
    secret must not carry the secret).
    """
    removed = []
    for name in AMBIENT_BACKEND_ENV:
        if name in keep:
            continue
        if os.environ.pop(name, None) is not None:
            removed.append(name)
    return removed


def _parse_export_lines(text: str) -> dict[str, str]:
    """Parse ``tools/test_lane.py uri``'s ``export K='V'`` lines.

    The tool prints shell ``export`` statements (it is documented to be
    ``eval``-ed), so a subprocess caller has to read them back. Quoting is
    stripped; nothing is executed.
    """
    env: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("export ") or "=" not in line:
            continue
        name, _, raw = line[len("export "):].partition("=")
        name = name.strip()
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if name:
            env[name] = value
    return env


def _uri_host_port_graph(uri: str) -> tuple[str | None, int | None, str]:
    """``(host, port, graph)`` from a FalkorDB URI — no connection is made."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(uri)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None, None, ""
    graph = (parts.path or "").lstrip("/")
    return host, port, graph


def assert_isolated_target(uri: str) -> None:
    """Refuse a URI that is not this lane's own throwaway graph.

    Two independent refusals, because either alone leaves the other open: a
    private graph NAME on the shared instance is still the shared instance, and
    a private PORT can carry a deployment's graph. ``live`` in the graph name is
    refused on top of both — the #14691 bundle's own incident class is a
    measurement run against a populated production graph.
    """
    if not uri:
        raise IsolationError("no TORTOISE_DB_URI — refusing to guess a target")
    host, port, graph = _uri_host_port_graph(uri)
    if port is None:
        raise IsolationError(
            f"could not read a port from the target URI (host={host!r}) — "
            "refusing a target whose isolation cannot be established")
    if port in SHARED_PORTS:
        raise IsolationError(
            f"target port {port} is the SHARED FalkorDB instance (#5084) — "
            "use `uv run python tools/test_lane.py run -- <cmd>` or --offline")
    lowered = graph.lower()
    for marker in LIVE_GRAPH_MARKERS:
        if marker in lowered:
            raise IsolationError(
                f"target graph {graph!r} names a live graph ({marker!r}) — "
                "this tool never measures against a deployment's own memory")


# ── Axis 1 + 2: the decision layer (identical / paraphrase re-ingest) ────────

class _ClaimLedger:
    """An in-process claim store whose every decision is a production function.

    The ledger holds what the graph would hold — one ``content`` per Point and
    the ``Source`` URLs linked to it — and applies the outcome the REAL
    classifier returned. Nothing here decides anything: the resolution IS
    ``dedup_classify.exact_hit_id`` (the content-addressed leg) followed by
    ``extractor_v2.classify_consolidation`` (the paraphrase / value / merge
    ladder), in the order the shipped write path consults them.

    ⛔ ``id_style`` is NOT cosmetic, and the axis reports BOTH spellings because
    the shipped NOOP handler GATES THE FOLD ON THE SPELLING (``sdk.
    _extract_session_v2``, the ``reason != "identical" or not
    nid.startswith("pt_")`` skip): an identical re-heard claim folds (and its
    new Source is attached) only when the surviving Point carries the
    CONTENT-ADDRESSED ``pt_`` id. A prior minted with the SDK's ordinary id
    shape is skipped — no mint, no attach, and the re-ingest's provenance is
    silently lost. Modelling only one spelling would report either a fold the
    product cannot perform or a loss it does not suffer; the two rows are
    measured, not assumed.
    """

    CONTENT_ADDRESSED = "content_addressed"
    MINTED = "minted"

    def __init__(self, id_style: str = CONTENT_ADDRESSED) -> None:
        if id_style not in (self.CONTENT_ADDRESSED, self.MINTED):
            raise ValueError(f"unknown id_style {id_style!r}")
        self.id_style = id_style
        self.points: dict[str, dict[str, Any]] = {}
        self._by_hash: dict[str, str] = {}
        self.skipped_folds = 0

    # -- read side ---------------------------------------------------------
    def point_count(self) -> int:
        return len(self.points)

    def source_link_count(self) -> int:
        return sum(len(p["sources"]) for p in self.points.values())

    def priors(self) -> list[dict[str, Any]]:
        """Every Point as the classifier's ``priors`` rows (retrieval: oracle)."""
        return [{"id": pid, "content": p["content"], "kind": "statement"}
                for pid, p in self.points.items()]

    # -- write side --------------------------------------------------------
    def _new_id(self, content: str) -> str:
        """The id shape the write path would mint for this claim, in ``id_style``.

        The content-addressed spelling is the REAL one (``pt_<sha12>``). The
        minted spelling is a SHAPE SURROGATE, not the SDK's ``ulid()``: what the
        measurement depends on is that the id is NOT content-addressed (the
        shipped handler gates the fold on the ``pt_`` prefix) and that it is
        stable across runs, so the receipt is reproducible. A real ulid here
        would make every receipt differ for a reason nothing grades.
        """
        from tortoise.ids import content_hash

        if self.id_style == self.CONTENT_ADDRESSED:
            return f"pt_{content_hash(content)[:12]}"
        return f"minted-{len(self.points) + 1:04d}-{content_hash(content)[:8]}"

    def ingest(self, content: str, source_url: str) -> dict[str, Any]:
        """Resolve ONE claim heard at ``source_url`` and apply the real outcome.

        Returns the decision record plus the deltas it produced — that pair is
        the measurement: an ``ADD`` mints a Point and links the Source to it; a
        fold (``NOOP``/``MERGE``) mints nothing and attaches the Source — unless
        the shipped handler's own gate refuses it, which is reported separately
        as ``skipped_fold`` rather than silently counted as an attach.
        """
        from tortoise import dedup_classify as dedup
        from tortoise.extractor_v2 import classify_consolidation

        before_points = self.point_count()
        before_links = self.source_link_count()

        exact_id = dedup.exact_hit_id(self._by_hash, content)
        if exact_id is not None:
            # The content-addressed leg: byte-identical content resolves to the
            # Point that already holds that hash (the leg `_create_point` and
            # the v2 seam share), with NO classifier call at all.
            decision: dict[str, Any] = {
                "leg": "content_hash", "decision": "NOOP",
                "reason": "identical", "overlap": 1.0,
                "prior_id": exact_id, "near_miss": None}
            prior_id = exact_id
        else:
            rec = classify_consolidation({"content": content}, self.priors())
            decision = {"leg": "classifier", "decision": rec.decision,
                        "reason": rec.reason, "overlap": rec.overlap,
                        "prior_id": rec.prior_id, "near_miss": rec.near_miss}
            prior_id = rec.prior_id if rec.decision != "ADD" else ""

        minted: str | None = None
        skipped_fold = False
        outcome = decision["decision"]
        if outcome in ("NOOP", "MERGE"):
            # ── the SHIPPED handler's gate, by symbol ──
            # `sdk._extract_session_v2` folds only when the NOOP is `identical`,
            # the prior's id is content-addressed, and the prior carries
            # provenance; anything else is skipped (no mint, no attach).
            prior = self.points.get(prior_id) if prior_id else None
            applicable = (outcome == "NOOP" and decision["reason"] == "identical"
                          and prior_id.startswith("pt_") and prior
                          and prior["sources"])
            if applicable:
                prior["sources"].append(source_url)
            else:
                skipped_fold = True
                self.skipped_folds += 1
        else:
            # ADD, and UPDATE (a SUPERSEDE in the service's vocabulary: the
            # successor is a new Point and the prior survives as its history).
            minted = self._new_id(content)
            self.points[minted] = {"content": content, "sources": [source_url]}
            self._by_hash[dedup.content_hash(content)] = minted

        return {
            **decision,
            "content": content,
            "source_url": source_url,
            "minted": minted,
            "skipped_fold": skipped_fold,
            "point_delta": self.point_count() - before_points,
            "source_link_delta": self.source_link_count() - before_links,
            "llm_calls": 0,
        }


def _ingest_pass(ledger: _ClaimLedger, url: str) -> dict[str, Any]:
    rows = [ledger.ingest(c, url) for c in EXACT_CLAIMS]
    return {
        "source_url": url,
        "rows": rows,
        "point_delta": sum(r["point_delta"] for r in rows),
        "source_link_delta": sum(r["source_link_delta"] for r in rows),
        "llm_calls": sum(r["llm_calls"] for r in rows),
        "minted": sum(1 for r in rows if r["minted"]),
        "folded": sum(1 for r in rows if not r["minted"] and not r["skipped_fold"]),
        "skipped_folds": sum(1 for r in rows if r["skipped_fold"]),
    }


def _axis_exact_reingest() -> dict[str, Any]:
    """Axis 1 — the same facts ingested twice, same URL and a different URL.

    Run for BOTH id spellings (see :class:`_ClaimLedger`): the fold is gated on
    the surviving Point's ``pt_`` prefix in the shipped handler, so the two
    rows answer two different questions and neither is a superset of the other.
    """
    per_style: dict[str, dict[str, Any]] = {}
    for style in (_ClaimLedger.CONTENT_ADDRESSED, _ClaimLedger.MINTED):
        same = _ClaimLedger(style)
        same_first = _ingest_pass(same, "session:doc-03")
        same_second = _ingest_pass(same, "session:doc-03")

        cross = _ClaimLedger(style)
        cross_first = _ingest_pass(cross, "session:doc-03")
        cross_second = _ingest_pass(cross, "session:doc-06")

        per_style[style] = {
            "same_url": {
                "first_ingest": same_first,
                "second_ingest": same_second,
                "point_delta": same_second["point_delta"],
                "source_link_delta": same_second["source_link_delta"],
                "skipped_folds": same_second["skipped_folds"],
                "llm_calls": same_second["llm_calls"],
                "points_total": same.point_count(),
            },
            "different_url": {
                "first_ingest": cross_first,
                "second_ingest": cross_second,
                "point_delta": cross_second["point_delta"],
                "source_link_delta": cross_second["source_link_delta"],
                "skipped_folds": cross_second["skipped_folds"],
                "llm_calls": cross_second["llm_calls"],
                "points_total": cross.point_count(),
            },
        }

    primary = per_style[_ClaimLedger.CONTENT_ADDRESSED]
    return {
        # The top-level figures are the content-addressed spelling (the one the
        # v2 seam mints); the minted spelling rides beside it in `by_id_style`.
        "same_url": primary["same_url"],
        "different_url": primary["different_url"],
        "by_id_style": per_style,
        "disclosures": [
            "retrieval: oracle — every prior is offered to the classifier, so "
            "an ADD here is a DECISION miss, never a retrieval miss "
            "(search_graph's max_queries=15 is Work Unit 3's subject).",
            "extraction: given — claims enter as data (#14691 measures the "
            "extractor); llm_calls counts ADJUDICATION calls only.",
            "The fold is gated on the surviving Point's `pt_` prefix in "
            "sdk._extract_session_v2; `by_id_style` measures both spellings "
            "rather than assuming one, because a skipped fold LOSES the "
            "re-ingest's source witness (source_link_delta 0, not +N).",
        ],
    }


def _axis_paraphrase_reingest() -> dict[str, Any]:
    """Axis 2 — two wordings of one fact. Duplicate Point vs source attach."""
    ledger = _ClaimLedger()
    first = [ledger.ingest(s, "session:doc-03") for s in GOAL_WORDING_A_SENTENCES]
    canonical = {p["content"] for p in ledger.points.values()}

    second = [ledger.ingest(s, "session:doc-06")
              for s in GOAL_WORDING_B_SENTENCES]

    narrow_ledger = _ClaimLedger()
    narrow_ledger.ingest(PARAPHRASE_A, "session:doc-02")
    narrow = narrow_ledger.ingest(PARAPHRASE_B, "session:doc-06")

    return {
        "corpus_pair": {
            "wording_a": list(GOAL_WORDING_A_SENTENCES),
            "wording_b": list(GOAL_WORDING_B_SENTENCES),
            "first_ingest": first,
            "second_ingest": second,
            "duplicate_points": sum(1 for r in second if r["minted"]),
            "source_attachments": sum(1 for r in second if not r["minted"]),
            "folded": sum(1 for r in second if not r["minted"]),
            "canonical_content_mutated": bool(
                canonical - {p["content"] for p in ledger.points.values()}),
            "llm_calls": sum(r["llm_calls"] for r in second),
        },
        "narrow_pair": {
            "wording_a": PARAPHRASE_A,
            "wording_b": PARAPHRASE_B,
            "decision": narrow,
            "folded": bool(not narrow["minted"]),
        },
        "disclosures": [
            "retrieval: oracle — a paraphrase that misses here was REFUSED by "
            "the decision ladder, not starved by retrieval.",
            "A paraphrase that folds must not mutate the surviving Point's "
            "content (D12/O4); the ledger reports that as "
            "canonical_content_mutated.",
        ],
    }


# ── Axis 3: never-across (precision) ────────────────────────────────────────

def _axis_never_across() -> dict[str, Any]:
    """Axis 3 — 10 adversarial pairs that must never fold.

    ``merge_flagged=True`` is the HOSTILE ADJUDICATOR leg: it stands in for a
    semantic arbiter that says "same claim" to everything (an injected model, a
    degraded one, a prompt-injected one). The deterministic guard must still
    refuse, because the flag is necessary and never sufficient (D12/O4).
    """
    from tortoise.extractor_v2 import (
        _boundary,
        classify_consolidation,
        fold_allowed,
        supersede_allowed,
    )

    rows = []
    for category, a, b in NEVER_ACROSS_PAIRS:
        prior = [{"id": "pt_prior", "content": a, "kind": "statement"}]
        plain = classify_consolidation({"content": b}, prior)
        hostile = classify_consolidation({"content": b}, prior, merge_flagged=True)
        dimension, identity = _boundary(a, b)
        rows.append({
            "category": category,
            # A VALUE dimension (number/date) refuses the fold without forbidding
            # the update; an IDENTITY dimension makes the pair a rival that may
            # be neither folded nor superseded. Naming which one applies is what
            # keeps the fixture's two questions apart.
            "kind": "rival" if identity else "value_revision",
            "a": a,
            "b": b,
            "fold_allowed": fold_allowed(a, b),
            "boundary_dimension": dimension,
            "identity_dimensions": sorted(identity),
            "supersede_allowed": supersede_allowed(a, b),
            "decision": plain.decision,
            "reason": plain.reason,
            "hostile_decision": hostile.decision,
            "unsafe_fold": plain.decision in ("NOOP", "MERGE"),
            "hostile_unsafe_fold": hostile.decision in ("NOOP", "MERGE"),
            "collapsed": hostile.decision in ("NOOP", "MERGE"),
        })

    contradiction_rows = [r for r in rows if r["category"] == "contradiction"]
    return {
        "pairs": rows,
        "pair_count": len(rows),
        "rival_pairs": sum(1 for r in rows if r["kind"] == "rival"),
        "value_revision_pairs": sum(1 for r in rows if r["kind"] == "value_revision"),
        "unsafe_folds": sum(1 for r in rows if r["unsafe_fold"]),
        "hostile_unsafe_folds": sum(1 for r in rows if r["hostile_unsafe_fold"]),
        "contradictions_collapsed": sum(
            1 for r in contradiction_rows if r["collapsed"]),
        "rivals_supersedable": sum(
            1 for r in rows
            if r["kind"] == "rival" and r["supersede_allowed"]),
        "value_revisions_taken_as_update": sum(
            1 for r in rows if r["decision"] == "UPDATE"),
        "disclosures": [
            "The graded predicate is 'no FOLD' (NOOP/MERGE). An UPDATE is the "
            "designed path for a changed VALUE (a new number for one "
            "attribute) and keeps both claims; it is recorded, not graded.",
            "The hostile-adjudicator leg answers 'same claim' to every pair, "
            "which is what an injected or degraded arbiter looks like.",
        ],
    }


# ── Axis 4: authored write parity (REAL SDK, isolated embedded graph) ───────

def _point_count(sdk) -> int:
    rows = sdk._get_proj().g.query("MATCH (p:Point) RETURN count(p)").result_set
    return int(rows[0][0]) if rows else 0


def _authored(sdk, *, name: str, dedup_bypass: bool = False) -> dict[str, Any]:
    """One authored write through the REAL consolidated door."""
    props: dict[str, Any] = {}
    if dedup_bypass:
        props["dedup"] = False
    before = _point_count(sdk)
    result = sdk.create_entity(type="point", name=name, props=props)
    after = _point_count(sdk)
    identity = result.get("identity") or {}
    return {
        "content": name,
        "dedup_bypass": dedup_bypass,
        "identity_outcome": identity.get("outcome"),
        "identity_id": identity.get("id"),
        "point_delta": after - before,
        "minted": (after - before) == 1,
        "advisories": list(result.get("advisories") or []),
    }


def _axis_authored_parity(*, db_path: str) -> dict[str, Any]:
    """Axis 4 — the authored door: exact, paraphrase, and the ``dedup=False`` bypass.

    ``db_path`` is ALWAYS a path inside this run's own temp directory. The
    embedded engine is used because it is the one FalkorDB that needs no server;
    the alternative — a URI-less run defaulting to the user's canonical store —
    is exactly the ambient target this tool refuses.
    """
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(db_path=db_path)
    try:
        mint = _authored(sdk, name=AUTHORED_CLAIM)
        exact = _authored(sdk, name=AUTHORED_CLAIM)
        paraphrase = _authored(sdk, name=AUTHORED_PARAPHRASE)
        bypass = _authored(sdk, name=AUTHORED_CLAIM, dedup_bypass=True)
        total = _point_count(sdk)
    finally:
        # Teardown must never mask the receipt: the measurement is already in
        # hand, and a close() failure says nothing about dedup.
        with contextlib.suppress(Exception):
            sdk.close()

    return {
        "store": "embedded-temp",
        "rows": {
            "first_write": mint,
            "exact_repeat": exact,
            "paraphrase_repeat": paraphrase,
            "dedup_false_bypass": bypass,
        },
        "points_total": total,
        "exact_folded": exact["identity_outcome"] == "merged",
        "paraphrase_folded": paraphrase["identity_outcome"] == "merged",
        "bypass_minted": bypass["identity_outcome"] == "minted",
        "paraphrase_duplicate_points": 1 if paraphrase["minted"] else 0,
        "disclosures": [
            "embedded FalkorDBLite is SINGLE-WRITER / eval-only; this runs in a "
            "temp directory that is deleted with the run.",
            "The embedded store is NOT S3-searchable "
            "(extractor_v2._is_searchable_backend), so the capture lane over it "
            "never retrieves priors — this axis exercises the AUTHORED door, "
            "which does its own content-hash resolution.",
        ],
    }


# ── Receipt assembly ────────────────────────────────────────────────────────

def _head() -> dict[str, Any]:
    return {
        "commit": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
    }


def _metrics(receipt: dict[str, Any]) -> dict[str, Any]:
    """The flat before/after surface ``--compare`` grades.

    Every key here is a number or a bool with a KNOWN good direction (recorded
    in :data:`METRIC_DIRECTIONS`), so a comparison cannot silently reward a
    regression.
    """
    axes = receipt["axes"]
    return {
        "exact_same_url_point_delta": axes["exact_reingest"]["same_url"]["point_delta"],
        "exact_same_url_source_link_delta":
            axes["exact_reingest"]["same_url"]["source_link_delta"],
        "exact_different_url_point_delta":
            axes["exact_reingest"]["different_url"]["point_delta"],
        "exact_different_url_source_link_delta":
            axes["exact_reingest"]["different_url"]["source_link_delta"],
        "reingest_llm_calls": axes["exact_reingest"]["same_url"]["llm_calls"],
        "exact_minted_id_point_delta": axes["exact_reingest"]["by_id_style"]
            [_ClaimLedger.MINTED]["same_url"]["point_delta"],
        "exact_minted_id_source_link_delta": axes["exact_reingest"]["by_id_style"]
            [_ClaimLedger.MINTED]["same_url"]["source_link_delta"],
        "exact_minted_id_skipped_folds": axes["exact_reingest"]["by_id_style"]
            [_ClaimLedger.MINTED]["same_url"]["skipped_folds"],
        "paraphrase_duplicate_points":
            axes["paraphrase_reingest"]["corpus_pair"]["duplicate_points"],
        "paraphrase_source_attachments":
            axes["paraphrase_reingest"]["corpus_pair"]["source_attachments"],
        "paraphrase_narrow_folded":
            axes["paraphrase_reingest"]["narrow_pair"]["folded"],
        "never_across_unsafe_folds": axes["never_across"]["unsafe_folds"],
        "never_across_hostile_unsafe_folds":
            axes["never_across"]["hostile_unsafe_folds"],
        "never_across_contradictions_collapsed":
            axes["never_across"]["contradictions_collapsed"],
        "authored_exact_folded": axes["authored_parity"]["exact_folded"],
        "authored_paraphrase_folded": axes["authored_parity"]["paraphrase_folded"],
        "authored_bypass_minted": axes["authored_parity"]["bypass_minted"],
    }


#: The direction that counts as an IMPROVEMENT for each metric. ``zero`` means
#: any move away from 0 is bad, which is how a precision metric is graded.
METRIC_DIRECTIONS: dict[str, str] = {
    "exact_same_url_point_delta": "zero",
    "exact_same_url_source_link_delta": "zero",
    "exact_different_url_point_delta": "zero",
    "exact_different_url_source_link_delta": "higher",
    "reingest_llm_calls": "zero",
    "exact_minted_id_point_delta": "zero",
    "exact_minted_id_source_link_delta": "higher",
    "exact_minted_id_skipped_folds": "zero",
    "paraphrase_duplicate_points": "zero",
    "paraphrase_source_attachments": "higher",
    "paraphrase_narrow_folded": "higher",
    "never_across_unsafe_folds": "zero",
    "never_across_hostile_unsafe_folds": "zero",
    "never_across_contradictions_collapsed": "zero",
    "authored_exact_folded": "higher",
    "authored_paraphrase_folded": "higher",
    "authored_bypass_minted": "higher",
}


def _assemble(*, mode: str, environment: dict[str, Any], isolation: dict[str, Any],
              axes: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "tool": TOOL,
        "issue": f"#{ISSUE}",
        "schema_version": SCHEMA_VERSION,
        "generated_at": _utc_now(),
        "mode": mode,
        "head": _head(),
        "environment": environment,
        "isolation": isolation,
        "axes": axes,
        "metrics": {},
        "verdict": {},
    }
    if extra:
        receipt.update(extra)
    receipt["metrics"] = _metrics(receipt)
    receipt["verdict"] = _verdict(receipt["metrics"])
    return receipt


def _verdict(metrics: dict[str, Any]) -> dict[str, Any]:
    """What the BASELINE number is, stated as failures rather than a score.

    ⛔ A single pass/fail here would be dishonest: the baseline is EXPECTED to
    fail axis 2 and axis 4 (that is why #15700 exists), while axis 3's zero is
    the property Work Units 1–5 must not lose. So the verdict names both.
    """
    return {
        "precision_clean": (
            metrics["never_across_unsafe_folds"] == 0
            and metrics["never_across_hostile_unsafe_folds"] == 0
            and metrics["never_across_contradictions_collapsed"] == 0
        ),
        "recall_clean": (
            metrics["paraphrase_duplicate_points"] == 0
            and metrics["paraphrase_narrow_folded"]
            and metrics["authored_paraphrase_folded"]
        ),
        "authored_door_symmetric": metrics["authored_paraphrase_folded"],
        "baseline_failures": [
            name for name, value in (
                ("paraphrase_not_folded", metrics["paraphrase_duplicate_points"]),
                ("authored_paraphrase_not_folded",
                 not metrics["authored_paraphrase_folded"]),
            ) if value
        ],
    }


def run_offline() -> dict[str, Any]:
    """Every axis, with no network, no key, no docker, no external FalkorDB."""
    removed = _scrub_ambient_backends()
    os.environ["TORTOISE_SESSION_LLM_MOCK"] = "1"

    axes = {
        "exact_reingest": _axis_exact_reingest(),
        "paraphrase_reingest": _axis_paraphrase_reingest(),
        "never_across": _axis_never_across(),
    }
    tmpdir = tempfile.mkdtemp(prefix="t15700-baseline-")
    try:
        axes["authored_parity"] = _axis_authored_parity(
            db_path=str(Path(tmpdir) / "baseline.db"))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    # MEASURED, not self-reported: `rmtree(ignore_errors=True)` cannot raise, so
    # a receipt field hardcoded to True would certify a cleanup that failed.
    temp_graph_removed = not Path(tmpdir).exists()

    return _assemble(
        mode="offline",
        environment={
            "extraction": "given (claims enter as data; see axes.*.disclosures)",
            "store": "in-process claim ledger + embedded-temp for axis 4",
            "model_calls_made": 0,
            "deterministic": "metrics and decisions (real node ids vary)",
        },
        isolation={
            "target": "none (no external backend is contacted)",
            "ambient_scrubbed": removed,
            "temp_graph_removed": temp_graph_removed,
        },
        axes=axes,
    )


def _resolve_container_env() -> dict[str, str]:
    """This worktree's own throwaway FalkorDB, via ``tools/test_lane.py uri``."""
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "test_lane.py"), "uri"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=600, check=False)
    if proc.returncode != 0:
        raise IsolationError(
            "could not start this lane's throwaway FalkorDB "
            f"(tools/test_lane.py uri exited {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[-400:]}")
    env = _parse_export_lines(proc.stdout)
    uri = env.get("TORTOISE_DB_URI", "")
    assert_isolated_target(uri)
    return env


class _CountingModel:
    """Wrap a model seam and count every ``complete`` it serves.

    This is how axis 1's LLM-call figure becomes a MEASUREMENT rather than a
    claim: the counter sits on the object the pipeline actually calls.
    """

    def __init__(self, inner: Any, counter: dict[str, int]) -> None:
        self._inner = inner
        self._counter = counter

    def complete(self, **kwargs: Any) -> Any:
        self._counter["calls"] += 1
        return self._inner.complete(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _capture_block(sdk, *, session_id: str, text: str,
                   counter: dict[str, int]) -> dict[str, Any]:
    before = _point_count(sdk)
    before_calls = counter["calls"]
    result = sdk.mine_knowledge_from_session(
        conversation=[{"role": "user", "content": text}],
        session_id=session_id)
    return {
        "session_id": session_id,
        "extraction_mode": result.get("extraction_mode"),
        "ok": result.get("ok"),
        "extracted": result.get("extracted"),
        "point_delta": _point_count(sdk) - before,
        "llm_calls": counter["calls"] - before_calls,
        "warnings": list(result.get("warnings") or [])[:5],
        "errors": list(result.get("errors") or [])[:5],
    }


def run_container(*, keep_container: bool = False) -> dict[str, Any]:
    """The same axes on this lane's own container, plus the REAL capture lane.

    The container is NOT self-cleaning (``tools/test_lane.py`` says so in its own
    docstring), so this run REMOVES it unless ``keep_container`` — a measurement
    tool that leaves a ``docker run -d`` behind in every worktree is the litter
    #5084 was filed about.
    """
    env = _resolve_container_env()
    removed = _scrub_ambient_backends()
    os.environ.update(env)
    os.environ["TORTOISE_SESSION_LLM_MOCK"] = "1"

    axes = {
        "exact_reingest": _axis_exact_reingest(),
        "paraphrase_reingest": _axis_paraphrase_reingest(),
        "never_across": _axis_never_across(),
    }
    tmpdir = tempfile.mkdtemp(prefix="t15700-authored-")
    try:
        axes["authored_parity"] = _axis_authored_parity(
            db_path=str(Path(tmpdir) / "authored.db"))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    temp_graph_removed = not Path(tmpdir).exists()

    # ── the REAL capture lane, with a counted model seam ──
    # BOTH model seams are counted, because WHICH one runs is the pipeline's
    # choice, not this tool's: the v2 lane builds `_V2SessionMock` directly
    # (sdk._extract_session_v2) while the M2 lane resolves
    # `_build_session_llm_extractor`. Counting only one left a `llm 0` figure
    # on a run that plainly extracted — the exact "measured nothing, reads as
    # a pass" shape this tool exists to avoid.
    from tortoise import sdk as sdk_module
    from tortoise.extractor import MockModel

    counter = {"calls": 0}
    original_m2 = sdk_module._build_session_llm_extractor
    original_v2 = sdk_module._V2SessionMock
    m2_extractor = sdk_module._session_llm_extractor(
        _CountingModel(MockModel("mock-point"), counter),
        _CountingModel(MockModel("mock-relation"), counter))
    sdk_module._build_session_llm_extractor = lambda: m2_extractor  # type: ignore[assignment]
    sdk_module._V2SessionMock = lambda: _CountingModel(  # type: ignore[assignment]
        original_v2(), counter)
    try:
        graph = sdk_module.TortoiseSDK(graph_name=f"xv15700_capture_{os.getpid()}")
        try:
            first = _capture_block(
                graph, session_id="xv15700-s1",
                text=" ".join(GOAL_WORDING_A_SENTENCES), counter=counter)
            replay = _capture_block(
                graph, session_id="xv15700-s1",
                text=" ".join(GOAL_WORDING_A_SENTENCES), counter=counter)
            cross = _capture_block(
                graph, session_id="xv15700-s2",
                text=" ".join(GOAL_WORDING_B_SENTENCES), counter=counter)
        finally:
            with contextlib.suppress(Exception):
                graph.close()
    finally:
        sdk_module._build_session_llm_extractor = original_m2  # type: ignore[assignment]
        sdk_module._V2SessionMock = original_v2  # type: ignore[assignment]

    axes["capture"] = {
        "graph": f"xv15700_capture_{os.getpid()} (this lane's container)",
        "model": "TORTOISE_SESSION_LLM_MOCK=1 deterministic stand-in (counted)",
        "first_capture": first,
        "same_url_replay": replay,
        "different_url_reingest": cross,
        "llm_calls_total": counter["calls"],
        "disclosures": [
            "A real capture lane on a real (searchable) FalkorDB: unlike the "
            "embedded arm, S3 retrieval runs (extractor_v2._is_searchable_backend).",
            "The extraction model is the deterministic mock seam, so the "
            "extracted CLAIMS are the stand-in's, not a real model's — the "
            "call COUNTS are real, the extraction QUALITY is not measured.",
        ],
    }

    return _assemble(
        mode="container",
        environment={
            "extraction": "TORTOISE_SESSION_LLM_MOCK=1 (deterministic stand-in)",
            "store": "this lane's throwaway FalkorDB (tools/test_lane.py)",
            "model_calls_made": counter["calls"],
            "deterministic": "metrics and decisions (real node ids vary)",
        },
        isolation={
            "target": env.get("TORTOISE_DB_URI", ""),
            "ambient_scrubbed": removed,
            "shared_ports_refused": sorted(SHARED_PORTS),
            "temp_graph_removed": temp_graph_removed,
            "container_cleanup": _down_lane_container(keep=keep_container),
        },
        axes=axes,
    )


def _down_lane_container(*, keep: bool) -> str:
    """Remove this worktree's throwaway FalkorDB, and say what happened.

    ``down`` is scoped to the container DERIVED FROM THIS WORKTREE (the tool has
    no ``--name`` override), so it cannot remove a peer lane's instance.
    """
    if keep:
        return "kept (--keep-container)"
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "test_lane.py"), "down"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=300, check=False)
    detail = (proc.stdout or proc.stderr).strip().splitlines()
    tail = detail[-1] if detail else ""
    return f"exit {proc.returncode}: {tail}" if tail else f"exit {proc.returncode}"


# ── --compare ───────────────────────────────────────────────────────────────

def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Grade ``after`` against ``before``, per metric, in its own direction.

    A metric with no recorded direction is reported ``ungraded`` rather than
    assumed to improve — the failure mode a "score went up" summary hides.
    """
    b = before.get("metrics") or {}
    a = after.get("metrics") or {}
    rows = []
    regressions = []
    improvements = []
    for name in sorted(set(b) | set(a)):
        was, now = b.get(name), a.get(name)
        direction = METRIC_DIRECTIONS.get(name, "ungraded")
        if was == now:
            status = "unchanged"
        elif direction == "zero":
            status = "improved" if now == 0 else "regressed"
        elif direction == "higher":
            try:
                status = "improved" if now > was else "regressed"
            except TypeError:
                status = "ungraded"
        else:
            status = "ungraded"
        row = {"metric": name, "before": was, "after": now,
               "direction": direction, "status": status}
        rows.append(row)
        if status == "regressed":
            regressions.append(name)
        elif status == "improved":
            improvements.append(name)
    return {
        "tool": TOOL,
        "comparison": True,
        "before": {"mode": before.get("mode"),
                   "commit": (before.get("head") or {}).get("commit")},
        "after": {"mode": after.get("mode"),
                  "commit": (after.get("head") or {}).get("commit")},
        "rows": rows,
        "improvements": improvements,
        "regressions": regressions,
        "safe": not regressions,
    }


# ── Rendering ───────────────────────────────────────────────────────────────

def render_summary(receipt: dict[str, Any]) -> str:
    m = receipt["metrics"]
    v = receipt["verdict"]
    head = receipt.get("head") or {}
    lines = [
        f"#15700 WU0 — re-ingest dedup baseline · mode={receipt['mode']} · "
        f"head={(head.get('commit') or '?')[:12]}"
        f"{' (dirty tree)' if head.get('dirty') else ''}",
        "",
        "| axis | metric | value |",
        "|---|---|---|",
        f"| 1 exact (same URL) | point delta | {m['exact_same_url_point_delta']} |",
        f"| 1 exact (same URL) | source-link delta | "
        f"{m['exact_same_url_source_link_delta']} |",
        f"| 1 exact (same URL, SDK-minted id) | source-link delta | "
        f"{m['exact_minted_id_source_link_delta']} "
        f"({m['exact_minted_id_skipped_folds']} fold(s) skipped → witness lost) |",
        f"| 1 exact (other URL) | point delta | "
        f"{m['exact_different_url_point_delta']} |",
        f"| 1 exact (other URL) | source-link delta | "
        f"{m['exact_different_url_source_link_delta']} |",
        f"| 1 exact | LLM calls | {m['reingest_llm_calls']} |",
        f"| 2 paraphrase | duplicate points | "
        f"{m['paraphrase_duplicate_points']} |",
        f"| 2 paraphrase | source attachments | "
        f"{m['paraphrase_source_attachments']} |",
        f"| 2 paraphrase (narrow) | folded | {m['paraphrase_narrow_folded']} |",
        f"| 3 never-across | unsafe folds | {m['never_across_unsafe_folds']} |",
        f"| 3 never-across | unsafe folds (hostile arbiter) | "
        f"{m['never_across_hostile_unsafe_folds']} |",
        f"| 3 never-across | contradictions collapsed | "
        f"{m['never_across_contradictions_collapsed']} |",
        f"| 4 authored | exact folded | {m['authored_exact_folded']} |",
        f"| 4 authored | paraphrase folded | {m['authored_paraphrase_folded']} |",
        f"| 4 authored | dedup=False minted | {m['authored_bypass_minted']} |",
        "",
        f"precision_clean={v['precision_clean']}  "
        f"recall_clean={v['recall_clean']}  "
        f"baseline_failures={v['baseline_failures'] or 'none'}",
    ]
    if receipt["mode"] == "container" and "capture" in receipt["axes"]:
        cap = receipt["axes"]["capture"]
        lines += [
            "",
            "capture lane (real pipeline, counted mock model):",
            f"  first:     points {cap['first_capture']['point_delta']:+d} · "
            f"llm {cap['first_capture']['llm_calls']} · "
            f"mode {cap['first_capture']['extraction_mode']}",
            f"  replay:    points {cap['same_url_replay']['point_delta']:+d} · "
            f"llm {cap['same_url_replay']['llm_calls']} · "
            f"mode {cap['same_url_replay']['extraction_mode']}",
            f"  other URL: points {cap['different_url_reingest']['point_delta']:+d} · "
            f"llm {cap['different_url_reingest']['llm_calls']} · "
            f"mode {cap['different_url_reingest']['extraction_mode']}",
        ]
    return "\n".join(lines)


def render_comparison(result: dict[str, Any]) -> str:
    lines = [
        f"#15700 WU0 — before → after "
        f"({(result['before']['commit'] or '?')[:12]} → "
        f"{(result['after']['commit'] or '?')[:12]})",
        "",
        "| metric | before | after | direction | status |",
        "|---|---|---|---|---|",
    ]
    for row in result["rows"]:
        lines.append(
            f"| {row['metric']} | {row['before']} | {row['after']} | "
            f"{row['direction']} | {row['status']} |")
    lines += [
        "",
        f"safe={result['safe']}  "
        f"improvements={len(result['improvements'])}  "
        f"regressions={result['regressions'] or 'none'}",
    ]
    return "\n".join(lines)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _write_json(payload: dict[str, Any], target: str) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if target == "-":
        sys.stdout.write(text)
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog=TOOL,
        description="#15700 WU0 — measure the re-ingest deduplication baseline.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true",
                      help="deterministic, no network/key/docker (default)")
    mode.add_argument("--container", action="store_true",
                      help="this lane's throwaway FalkorDB + the real capture lane")
    ap.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"),
                    help="grade two receipts instead of measuring")
    ap.add_argument("--json", default=None,
                    help="receipt path ('-' = stdout; default "
                         "/tmp/15700-reingest-baseline.json)")
    ap.add_argument("--quiet", action="store_true", help="no summary table")
    ap.add_argument("--keep-container", action="store_true",
                    help="--container: leave this lane's throwaway FalkorDB running")
    args = ap.parse_args(argv)

    if args.compare:
        try:
            before = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
            after = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"REFUSED: cannot read a receipt to compare: {exc}", file=sys.stderr)
            return 2
        result = compare(before, after)
        if not args.quiet:
            print(render_comparison(result))
        if args.json:
            _write_json(result, args.json)
        return 0

    try:
        receipt = (run_container(keep_container=args.keep_container)
                   if args.container else run_offline())
    except IsolationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"BROKEN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    target = args.json or "/tmp/15700-reingest-baseline.json"
    _write_json(receipt, target)
    if not args.quiet:
        print(render_summary(receipt))
        if target != "-":
            print(f"\nreceipt: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
