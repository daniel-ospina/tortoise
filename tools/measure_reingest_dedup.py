#!/usr/bin/env python3
"""#15700 Work Unit 0 — the re-ingest deduplication BASELINE receipt.

WHAT THIS IS (and what it is NOT)
---------------------------------
This tool MEASURES. It changes no product behaviour, adds no MCP tool, and
touches no ontology: it records the four baseline axes #15700's Work Unit 0
names, so Work Units 1–5 can be graded against a before/after instead of
against a memory of what "felt" duplicated.

    axis 1  exact re-ingest   — same URL and different URL: point delta,
                                source-link delta. (Adjudication CALLS are NOT
                                measured on this path — the ladder takes the
                                arbiter's verdict as an argument and consults no
                                model; see `cost` and `coverage`.)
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

    ⛔ Three disclosures make the numbers honest rather than convenient, and
    they ride the receipt (``axes.*.disclosures``, ``coverage``) as well as this
    docstring:

    * ``retrieval: oracle`` — the ledger offers EVERY prior to the classifier.
      The shipped extraction path retrieves a bounded window instead
      (``search_graph``'s shared ``max_queries=15``, no dense leg). So axis 1/2
      measure the DECISION layer in isolation: an ADD there is a decision
      failure, never a retrieval miss. Deliberate — Work Unit 3 fixes both
      layers and this tool must be able to say which one moved.
    * ``extraction: given`` — claims enter as data. The extractor is not
      measured (it is #14691's subject).
    * ``adjudication: NOT MEASURED offline`` — the offline ladder performs no
      adjudication call to count: ``extractor_v2.classify_consolidation`` is a
      pure function that TAKES the arbiter's verdict (``merge_flagged``) as an
      argument, and ``dedup_classify.exact_hit_id`` consults no model either.
      There is no model seam on this path to wrap, so this receipt publishes
      the figure as ``None`` rather than as a literal ``0`` that would read the
      same on today's code and after every Work Unit (#15700's subject). The
      COUNTED figure is ``--container``'s capture block, which drives the real
      ``mine_knowledge_from_session`` with a counted model seam.
      ⛔ 0 calls IS the defect #15700 names, but it is a fact about the ladder
      (readable in the code), not a number this run measured.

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
``1`` the run itself broke (the ``BROKEN:`` line on stderr says where; no
receipt is written), ``3`` ``--compare`` found
the comparison UNSAFE or NOT COMPARABLE — the grading path's verdict, distinct
from all three measurement outcomes, so a caller can tell "the fix regressed
precision" from "the tool broke".
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
#
# `print` + `SystemExit(2)`, NOT `SystemExit(<message>)`: a bare message exits 1,
# which this file documents as "the run itself broke" — an environment refusal
# reported as a tool failure. 2 is this file's own "refused / usage" verdict.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        f"tools/measure_reingest_dedup.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/measure_reingest_dedup.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
#: 3 — the metric surface changed (2026-12-10): `reingest_llm_calls` left the
#: graded set, then the per-axis `llm_calls` fields were DELETED and
#: `cost.offline_adjudication_calls` became `None` (the offline ladder has no
#: adjudication seam, so it cannot be counted); `never_across_rivals_closed`
#: replaced the word-matching `never_across_rivals_superseded`; and
#: `paraphrase_skipped_folds` was added. A comparison across a version change is
#: refused by :func:`compare` rather than graded, because a metric that did not
#: exist cannot have "improved".
#: 4 — `canonical_content_mutated` was DELETED (the ledger can never mutate a
#: stored content, so the field could only ever read False: an inert self-report
#: on the D12/O4 property, now declared in `coverage.does_not_measure`), and
#: `exact_different_url_skipped_folds` was graded — the axis published the
#: primary leg's skipped folds and no metric read them.
#: ⛔ STAYS 4 at #15700 Work Unit 3, and the reason is the guard's own rule: the
#: version bumps when the GRADED metric surface changes, so that a metric that did
#: not exist cannot read as one that "improved". Work Unit 3 replaced this
#: ledger's TRANSCRIPTION of the write path with a CALL into
#: `tortoise.dedup_service` — the same nine metrics, in the same directions, over
#: the same four axes. What changed is a row's diagnostic fields (`outcome`,
#: `leg`) and the FACT that `skipped_fold` can no longer be produced (the service
#: has no such state), and both are published in `coverage.transcribed_seams` so a
#: reader cannot take the structural zero for a measured one. Bumping here would
#: have refused the very comparison Work Unit 5 exists to produce, for a reason
#: the graded surface does not support.
SCHEMA_VERSION = 4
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
    "ColdPath Logistics offers a 9pm cutoff and a validated cold-chain "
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

#: Axis 3's adversarial fixture. ``category`` names the SEMANTIC dimension the
#: pair turns on (the failure a reader would name), which is NOT always the
#: dimension ``extractor_v2._identity_differences`` reports: several of these
#: pairs are refused as ``substituted_content`` (the generic arm) because that is
#: the dimension the boundary's vocabulary has for a one-sided content token.
#: ⛔ So the receipt carries the ACTUAL refusing dimension per row
#: (``boundary_dimension`` / ``identity_dimensions``) beside the label, and a
#: finding about a label/dimension mismatch is answered by that field rather than
#: by assuming the label grades the boundary.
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
    # ⛔ Byte-for-byte from doc-01: "order cutoff" is NORDICFREIGHT's 6pm
    # sentence, not this one. Inserting it made this axis measure a claim the
    # corpus never states — the invented-name shape #14691's T5 grades.
    "ColdPath Logistics offers a 9pm cutoff and a validated cold-chain certificate.",
)

#: Axis 4's authored-write claim and its paraphrase.
AUTHORED_CLAIM = "Our cash buffer is 31,000 pounds and is committed to the March payments."
AUTHORED_PARAPHRASE = (
    "The 31,000 pound cash buffer is committed to March supplier payments."
)


class IsolationError(RuntimeError):
    """The requested target is not isolated — refuse the run (exit 2)."""


# ── Small helpers ───────────────────────────────────────────────────────────

def _git(*args: str) -> str | None:
    """Git's answer, or ``None`` when git COULD NOT ANSWER.

    ⛔ Never ``""`` on failure. `_head()` publishes `dirty` from this, and
    `"" -> bool("") -> False` turns "could not ask" into "verified clean" — a
    measurement taken where git timed out (a loaded cell) or in a non-git
    checkout is then recorded as clean AT A COMMIT, which is the exact
    false-clean the dirty-receipt warning exists to prevent, on the one path
    where it matters most. Measured in review: with git failing, `_head()` was
    `{'commit': '', 'branch': '', 'dirty': False}`.
    """
    try:
        out = subprocess.run(
            ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
            timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def _utc_now() -> str:
    """UTC timestamp; ``SOURCE_DATE_EPOCH`` makes a run byte-reproducible."""
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if epoch.isdigit():
        return datetime.fromtimestamp(int(epoch), tz=UTC).isoformat()
    return datetime.now(UTC).isoformat()


@contextlib.contextmanager
def _no_ambient_backends(also_restore: tuple[str, ...] = ()):
    """Run the block with every ambient backend variable REMOVED, then restore.

    ⛔ The restore is not politeness — it is the difference between a measurement
    and a poisoned pytest shard (measured on this change's first review): the
    scrub `os.environ.pop`s 17 names, and this tool is called IN-PROCESS by its
    own test. Without a restore, every module collected later in the same pytest
    process loses `TORTOISE_DB_URI` — 97 files of shard `a` run after this test —
    so the docker lane silently certifies EMBEDDED behaviour and every
    `embedded_only` carve-out test stops skipping (#2062's incident class, and
    `tests/conftest.py`'s per-test env snapshot cannot repair it because a
    module-scoped fixture has already run by the time it snapshots).

    Yields the names actually removed (never the values — a report about a secret
    must not carry the secret).

    ``also_restore`` names variables the CALLER will SET inside the block (the
    ``--container`` lane installs the lane URI and ports there). They are
    snapshotted too, so the restore removes a value that did not exist before.
    ⛔ Without it the container lane left a DEAD `TORTOISE_DB_URI` in the caller's
    environment pointing at a container it had just removed — the same #2062
    poisoning, one function over (measured in review).
    """
    saved: dict[str, str] = {}
    removed: list[str] = []
    # Names the CALLER may set inside the block. Snapshot them by VALUE too: a
    # seam variable the caller already had (an `eval "$(test_lane.py uri)"`
    # shell exports TORTOISE_TEST_DOCKER_PORT) must come back as its value, not
    # be deleted. Measured in review: absence-only snapshotting left the caller
    # pointing at a removed container's port.
    extra_saved = {n: os.environ[n] for n in also_restore if n in os.environ}
    absent_at_entry = {n for n in (*AMBIENT_BACKEND_ENV, *also_restore)
                       if n not in os.environ}
    mock_saved = os.environ.get("TORTOISE_SESSION_LLM_MOCK")
    try:
        for name in AMBIENT_BACKEND_ENV:
            value = os.environ.pop(name, None)
            if value is not None:
                saved[name] = value
                removed.append(name)
        os.environ["TORTOISE_SESSION_LLM_MOCK"] = "1"
        yield removed
    finally:
        os.environ.pop("TORTOISE_SESSION_LLM_MOCK", None)
        if mock_saved is not None:
            os.environ["TORTOISE_SESSION_LLM_MOCK"] = mock_saved
        for name in absent_at_entry:
            # Set inside the block (or never present): remove it, so a caller
            # cannot inherit a target that no longer exists.
            os.environ.pop(name, None)
        for name, value in {**extra_saved, **saved}.items():
            os.environ[name] = value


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
    # A private PORT on a REMOTE host is still not this lane's throwaway graph:
    # the port check alone certified `docker://prod-falkor.example.com:16420/x`
    # as "isolated", which is the one thing this predicate must never say.
    if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        raise IsolationError(
            f"target host {host!r} is not loopback — this tool measures a "
            "throwaway instance on THIS box (tools/test_lane.py), never a "
            "remote or hosted backend")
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
        self.same_source_noops = 0
        # ⛔ NO adjudication counter here, deliberately. This ledger calls the
        # PRODUCTION `classify_consolidation` / `exact_hit_id`, and neither
        # consults a model: the arbiter's verdict (`merge_flagged`) is an
        # ARGUMENT to the classifier, not a call it makes. A `self.model_calls`
        # field could therefore only ever read the literal 0 it was initialised
        # to — it would read 0 after Work Units 1-5 as well, however the ladder
        # is rewired, which is a self-report dressed as a measurement. The
        # counted figure is `_capture_block`'s (`--container`), which wraps the
        # real model seam; `coverage.does_not_measure` carries the disclosure.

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

        ⛔ THE DECISION IS THE SERVICE'S, not a transcription of it. Before
        #15700 this ledger re-implemented the shipped write path's rung order
        (``exact_hit_id``, then ``classify_consolidation``, then
        ``identity_outcome``) and TRANSCRIBED the SDK's inline NOOP filter
        (`reason == "identical"` + the ``pt_`` id prefix + capture provenance) —
        a filter that was INLINE in ``sdk._extract_session_v2`` and therefore
        unimportable. Work Unit 3 deletes that filter and routes every fold
        through ``tortoise.dedup_service``, so the transcription is replaced by
        a CALL: this ledger now asks the product's one engine what happens, and
        reports its five-outcome answer.

        That replacement is the instrument's own instruction
        (``coverage.transcribed_seams`` said the lane removing the gate must not
        trust ``exact_minted_id_skipped_folds`` until the transcription went with
        it). It also makes the measurement STRONGER: `skipped_fold` is no longer
        a locally-derived flag — the service has no such state, so the row is
        always ``False`` and a fold can never be lost between the decision and
        the write without the graph delta showing it.

        Returns the decision record plus the deltas it produced — that pair is
        the measurement: ``NEW`` mints a Point and links the Source; a fold
        (``NOOP`` / ``ATTACH_SOURCE`` / ``MERGE_ATTACHMENTS``) mints nothing and,
        on ``ATTACH_SOURCE``, links the new document to the surviving claim.
        """
        from tortoise.dedup_service import (
            CallerMode,
            DedupOutcome,
            resolve_claim,
        )
        from tortoise.ids import content_hash

        before_points = self.point_count()
        before_links = self.source_link_count()

        priors = self.priors()
        decision = resolve_claim(
            {"content": content},
            priors,
            mode=CallerMode.EXTRACTION,
            prior_sources={pid: tuple(p["sources"])
                           for pid, p in self.points.items()},
            source=source_url,
        )
        outcome = decision.outcome
        prior_id = decision.prior_id

        minted: str | None = None
        same_source_noop = False
        attached = False
        if outcome is DedupOutcome.NEW:
            minted = self._new_id(content)
            # `event_id` models the capture lane's provenance stamp: a Point the
            # extractor minted under a session carries one; an authored point
            # does not (that is the `minted` id style here).
            self.points[minted] = {"content": content, "sources": [source_url],
                                   "event_id": self.id_style == self.CONTENT_ADDRESSED}
            self._by_hash[content_hash(content)] = minted
        elif outcome is DedupOutcome.ATTACH_SOURCE:
            self.points[prior_id]["sources"].append(source_url)
            attached = True
        elif outcome is DedupOutcome.NOOP:
            same_source_noop = True
            self.same_source_noops += 1
        elif outcome is DedupOutcome.MERGE_ATTACHMENTS:
            # D12/O4's UNION: the survivor keeps its canonical text and gains the
            # candidate's attachments. In this ledger's model the attachment is
            # the Source link, so an absent one is attached and a present one is
            # an idempotent no-op — exactly the split above.
            if source_url in self.points[prior_id]["sources"]:
                same_source_noop = True
                self.same_source_noops += 1
            else:
                self.points[prior_id]["sources"].append(source_url)
                attached = True
        else:  # SUPERSEDE — a value revision: a new claim for a changed value.
            minted = self._new_id(content)
            self.points[minted] = {"content": content, "sources": [source_url],
                                   "event_id": self.id_style == self.CONTENT_ADDRESSED}
            self._by_hash[content_hash(content)] = minted

        return {
            "leg": decision.match_method or "service",
            "decision": decision.decision,
            "outcome": decision.outcome.value,
            "reason": decision.reason,
            "overlap": decision.overlap,
            "prior_id": decision.prior_id,
            "near_miss": dict(decision.near_miss) if decision.near_miss else None,
            "content": content,
            "source_url": source_url,
            "minted": minted,
            # ⛔ The service has NO skipped-fold state: a fold it decides is
            # applied by the caller, so a fold can no longer be decided and then
            # dropped by a handler gate. Reported for schema stability.
            "skipped_fold": False,
            "same_source_noop": same_source_noop,
            "attached": attached,
            "point_delta": self.point_count() - before_points,
            "source_link_delta": self.source_link_count() - before_links,
        }


def _ingest_pass(ledger: _ClaimLedger, url: str) -> dict[str, Any]:
    rows = [ledger.ingest(c, url) for c in EXACT_CLAIMS]
    return {
        "source_url": url,
        "rows": rows,
        "point_delta": sum(r["point_delta"] for r in rows),
        "source_link_delta": sum(r["source_link_delta"] for r in rows),
        "minted": sum(1 for r in rows if r["minted"]),
        "folded": sum(1 for r in rows if not r["minted"] and not r["skipped_fold"]),
        "attached": sum(1 for r in rows if r["attached"]),
        "skipped_folds": sum(1 for r in rows if r["skipped_fold"]),
        "same_source_noops": sum(1 for r in rows if r["same_source_noop"]),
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
                "points_total": same.point_count(),
            },
            "different_url": {
                "first_ingest": cross_first,
                "second_ingest": cross_second,
                "point_delta": cross_second["point_delta"],
                "source_link_delta": cross_second["source_link_delta"],
                "skipped_folds": cross_second["skipped_folds"],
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
            "extractor). Adjudication CALLS are not counted on this path: "
            "`classify_consolidation` takes the arbiter's verdict as an "
            "argument and consults no model, so there is no seam to wrap "
            "(see receipt.coverage.does_not_measure).",
            "The fold is gated on the surviving Point's `pt_` prefix in "
            "sdk._extract_session_v2; `by_id_style` measures both spellings "
            "rather than assuming one, because a skipped fold LOSES the "
            "re-ingest's source witness (source_link_delta 0, not +N).",
        ],
    }


def _attachment_count(rows: list[dict[str, Any]]) -> int:
    """Rows that LINKED a source: the WRITE half of the fold/attach split.

    ⛔ Not the same question as "how many folded". A row whose shipped stage-2
    outcome was ``ATTACH_SOURCE`` added a link; an idempotent same-source
    re-read (``noop``) and a fold the handler SKIPPED added none. Counting the
    decision instead published two fields that could never disagree, and let a
    ``same_source_noop`` read as an attachment on a ``higher`` metric — so this
    is derived from ``attached``, which the ledger sets from that shipped word,
    and the folds are counted separately.
    """
    return sum(1 for r in rows if r["attached"])


def _axis_paraphrase_reingest(*, first_source: str = "session:doc-03",
                              second_source: str = "session:doc-06"
                              ) -> dict[str, Any]:
    """Axis 2 — two wordings of one fact. Duplicate Point vs source attach.

    The two source keys are parameters ONLY so the fold/attach split can be
    measured where the two disagree: pass the SAME key twice and the second pass
    is an idempotent re-read (it folds and attaches nothing). The corpus pair
    itself always uses two documents.
    """
    ledger = _ClaimLedger()
    first = [ledger.ingest(s, first_source) for s in GOAL_WORDING_A_SENTENCES]

    second = [ledger.ingest(s, second_source)
              for s in GOAL_WORDING_B_SENTENCES]

    narrow_ledger = _ClaimLedger()
    narrow_ledger.ingest(PARAPHRASE_A, first_source)
    narrow = narrow_ledger.ingest(PARAPHRASE_B, second_source)

    return {
        "corpus_pair": {
            "wording_a": list(GOAL_WORDING_A_SENTENCES),
            "wording_b": list(GOAL_WORDING_B_SENTENCES),
            "first_ingest": first,
            "second_ingest": second,
            "duplicate_points": sum(1 for r in second if r["minted"]),
            # ── two facts, two names, two derivations ──
            # `source_attachments` is the WRITE count (`_attachment_count`):
            # rows whose shipped stage-2 outcome was ATTACH_SOURCE, i.e. the
            # ones that really linked this document to the surviving Point.
            # `folded` is the DECISION count: the gate admitted the fold,
            # whether that fold attached a new source or was an idempotent
            # same-source re-read.
            # ⛔ They used to be one expression under two names, which made the
            # receipt publish two fields that could never disagree — and made
            # a fold the shipped handler SKIPPED, or a NOOP that linked
            # nothing, read as an attachment on a `higher` metric.
            "source_attachments": _attachment_count(second),
            "folded": sum(
                1 for r in second if not r["minted"] and not r["skipped_fold"]),
            "skipped_folds": sum(1 for r in second if r["skipped_fold"]),
            # ⛔ NOT a content-mutation probe. `canonical_content_mutated` used
            # to sit here and could only ever read False: this ledger never
            # assigns to a stored `content` (an ADD seeds a new point, a fold
            # appends a source), so the D12/O4 question "does a fold preserve
            # the surviving Point's content" was answered by construction and a
            # reader took `false` as evidence about the PRODUCT's merge write
            # path. Deleted, like `reingest_llm_calls`; `coverage.
            # does_not_measure` declares the property unmeasured here.
        },
        "narrow_pair": {
            "wording_a": PARAPHRASE_A,
            "wording_b": PARAPHRASE_B,
            "decision": narrow,
            "folded": bool(not narrow["minted"] and not narrow["skipped_fold"]),
        },
        "disclosures": [
            "retrieval: oracle — a paraphrase that misses here was REFUSED by "
            "the decision ladder, not starved by retrieval.",
            "D12/O4 CONTENT PRESERVATION is NOT measured here: this ledger "
            "never rewrites a stored content, so it cannot observe whether the "
            "product's fold path does. See coverage.does_not_measure.",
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
            # ⛔ The PLAIN leg, not the hostile one. This used to repeat
            # `hostile.decision in (...)` under a second name, which made the
            # graded `contradictions_collapsed` a one-row slice of
            # `hostile_unsafe_folds` — the hostile leg answers "same claim" to
            # EVERY pair by construction, so the question "does the product fold
            # a contradiction" was never measured on its own. The hostile leg is
            # already carried by `hostile_unsafe_fold`.
            "collapsed": plain.decision in ("NOOP", "MERGE"),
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
        # The OTHER half of the D12/O4 boundary: a rival "may be neither folded
        # nor superseded". A decision that closes one anyway is a rival retired,
        # and a fold-only predicate cannot see it (measured: patching the
        # classifier to return UPDATE for every pair left unsafe_folds at 0).
        # ⛔ FAIL-CLOSED ON THE WORD, not word-matching. For a rival the ONLY
        # correct decision is the "nothing happened" word, so every other word
        # is a closing — including one this tool has never seen. Grading
        # `== "UPDATE"` read 0 the day Work Unit 2 renames that outcome
        # (SUPERSEDE), which is a false PASS on the property R2/R6 exist for;
        # any non-ADD word is counted instead, so a rename cannot buy silence.
        "rivals_closed": sum(
            1 for r in rows if r["kind"] == "rival" and r["decision"] != "ADD"),
        # VALUE-REVISION rows only: a rival decided UPDATE is a rival CLOSED
        # (`rivals_closed`), not a value revision, and counting it here told a
        # reader that nine extra value revisions occurred.
        "value_revisions_taken_as_update": sum(
            1 for r in rows
            if r["kind"] == "value_revision" and r["decision"] == "UPDATE"),
        "disclosures": [
            "The graded FOLD predicate is 'no FOLD' (NOOP/MERGE). For a "
            "value-revision pair an UPDATE is the designed path for a changed "
            "VALUE (a new number for one attribute) and keeps both claims: it "
            "is recorded, not graded. For a RIVAL every non-ADD decision is "
            "graded by `never_across_rivals_closed` — a rival may be neither "
            "folded nor superseded.",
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
        # ⛔ Graded on the GRAPH DELTA, not on the outcome WORD. #15144's
        # `identity.outcome` vocabulary (`minted`/`merged`) is Work Unit 2's to
        # rename, and a metric that flips false on a rename is a false
        # regression on a designed change (measured: same deltas + renamed
        # words flipped all three). The word stays on the rows for a reader.
        "exact_folded": exact["point_delta"] == 0,
        "paraphrase_folded": paraphrase["point_delta"] == 0,
        "bypass_minted": bypass["point_delta"] == 1,
        "paraphrase_duplicate_points": max(0, paraphrase["point_delta"]),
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
    status = _git("status", "--porcelain")
    return {
        "commit": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        # None = UNKNOWN provenance, never "clean": see `_git`.
        "dirty": None if status is None else bool(status),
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
        # ⛔ The PRIMARY (content-addressed) cross-URL leg's skipped folds. It
        # was published on the axis and read by NOTHING: the minted leg's
        # count was graded, this one was not, and `source_link_delta` cannot
        # stand in for it because it is a `higher` metric — ANY nonzero value
        # reads as the good thing, so a receipt that skipped 2 of 3 folds (the
        # second document's source witness lost twice) still published
        # `precision_clean=True` and an unchanged `baseline_failures`.
        "exact_different_url_skipped_folds":
            axes["exact_reingest"]["different_url"]["skipped_folds"],
        # ⛔ NOT a graded metric, and deliberately absent from METRIC_DIRECTIONS:
        # the dedup ladder consults no model today (0 is the DEFECT), so
        # `direction=zero` would brand the intended fix a regression while
        # `0 -> 0` could never appear as an improvement either. It is REPORTED
        # under `cost` instead — visible to a reader, not scored. The real
        # measured count (mode `--container`) is `cost.capture_llm_calls`.
        # The witness loss lands on the CROSS-URL axis: a re-read of the SAME
        # document from the same source is idempotent either way (the source is
        # already linked, so there is nothing to lose), while a second document
        # restating the fact has nowhere to attach when the surviving Point's id
        # is not content-addressed.
        "exact_minted_id_point_delta": axes["exact_reingest"]["by_id_style"]
            [_ClaimLedger.MINTED]["different_url"]["point_delta"],
        "exact_minted_id_source_link_delta": axes["exact_reingest"]["by_id_style"]
            [_ClaimLedger.MINTED]["different_url"]["source_link_delta"],
        "exact_minted_id_skipped_folds": axes["exact_reingest"]["by_id_style"]
            [_ClaimLedger.MINTED]["different_url"]["skipped_folds"],
        "paraphrase_duplicate_points":
            axes["paraphrase_reingest"]["corpus_pair"]["duplicate_points"],
        "paraphrase_source_attachments":
            axes["paraphrase_reingest"]["corpus_pair"]["source_attachments"],
        "paraphrase_narrow_folded":
            axes["paraphrase_reingest"]["narrow_pair"]["folded"],
        # ⛔ The WITNESS half of axis 2. The corpus pair's second pass is a
        # DIFFERENT document (`session:doc-06`), so a fold there must ATTACH its
        # source; a fold the shipped handler SKIPS leaves the re-ingest's
        # provenance with nowhere to land. Ungraded, that state read as recall
        # FIXED: `duplicate_points` only counts mints, so fold-but-skip gave
        # `duplicate_points 0 / source_attachments 0 / safe=True`, swapping
        # duplicate noise for lost provenance and calling it permission.
        "paraphrase_skipped_folds":
            axes["paraphrase_reingest"]["corpus_pair"]["skipped_folds"],
        "never_across_unsafe_folds": axes["never_across"]["unsafe_folds"],
        "never_across_hostile_unsafe_folds":
            axes["never_across"]["hostile_unsafe_folds"],
        "never_across_contradictions_collapsed":
            axes["never_across"]["contradictions_collapsed"],
        # A rival closed by any word is the other half of D12/O4: the boundary
        # says a rival "may be neither folded nor superseded". Folding alone is
        # a predicate that cannot see a silent retirement, and matching the
        # RETIREMENT WORD is a predicate that cannot see a rename.
        "never_across_rivals_closed": axes["never_across"]["rivals_closed"],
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
    "exact_different_url_skipped_folds": "zero",
    "exact_minted_id_point_delta": "zero",
    "exact_minted_id_source_link_delta": "higher",
    "exact_minted_id_skipped_folds": "zero",
    "never_across_rivals_closed": "zero",
    "paraphrase_duplicate_points": "zero",
    "paraphrase_skipped_folds": "zero",
    "paraphrase_source_attachments": "higher",
    "paraphrase_narrow_folded": "higher",
    "never_across_unsafe_folds": "zero",
    "never_across_hostile_unsafe_folds": "zero",
    "never_across_contradictions_collapsed": "zero",
    "authored_exact_folded": "higher",
    "authored_paraphrase_folded": "higher",
    "authored_bypass_minted": "higher",
}


#: What this instrument does NOT measure, and what that means for the before/after
#: Work Unit 5 is told to produce with it. Published in every receipt because a
#: measurement that stays silent about its blind spots reads as coverage.
COVERAGE: dict[str, Any] = {
    "measures": [
        "the DECISION layer: exact/content-addressed resolution, the paraphrase "
        "and value/merge ladder, the never-across boundary (fold AND supersede), "
        "and the authored door's own content-hash resolution",
        "the authored door end to end (`create_entity(type='point')`) on a real "
        "SDK + real embedded graph",
        "the real capture lane (mode `--container` only): points, extracted "
        "count, extraction mode and the model calls it actually made",
    ],
    "does_not_measure": [
        "RE-INGEST ADJUDICATION CALLS on the offline axes (1-2): the ladder "
        "consults no adjudicator — `extractor_v2.classify_consolidation` is a "
        "PURE function that takes the arbiter's verdict (`merge_flagged`) as an "
        "argument, and `dedup_classify.exact_hit_id` consults no model — so "
        "there is no model seam here to count and the receipt publishes "
        "`cost.offline_adjudication_calls: None` rather than a literal 0 that "
        "would read 0 after every Work Unit. The COUNTED figure is "
        "`cost.capture_*` (mode `--container`), which wraps the real model seam.",
        "RETRIEVAL: axes 1-2 are fed every prior (oracle). `search_graph`'s "
        "shared `max_queries=15`, the missing dense leg and per-leg budgets "
        "(Work Unit 3.2) are invisible here — the prior-recall instrument for "
        "that is `tools/candidate_recall_11901.py`.",
        "`hard_never_across_difference` (Work Unit 1.1): the extracted guard "
        "does not exist yet, so axis 3 grades the boundary functions it will be "
        "extracted FROM (`_boundary`/`fold_allowed`/`supersede_allowed`).",
        "D12/O4 CONTENT PRESERVATION across a fold: the axes run an in-process "
        "ledger whose fold only APPENDS a source, so it cannot answer whether "
        "the product's merge write path rewrites the surviving Point's content "
        "(`_ClaimLedger.ingest` never assigns a stored `content`, which is why "
        "the old `canonical_content_mutated` field could only ever read False). "
        "Measuring that needs the real SDK door, not this ledger.",
        "PROVENANCE: per-link quotes, `Point.quote` vs `public.relation.quote`, "
        "`lastExtractedFingerprint` replay (Work Units 1.2/1.3) — no metric here "
        "reads either store.",
        "THE PARAPHRASE TIER'S OWN PRECISION. Axis 3 grades the STRICT ladder "
        "(`extractor_v2.classify_consolidation`) — the conservative boundary this "
        "instrument has always graded — while the fold that clears axis 2 is "
        "`dedup_service.resolve_claim`'s value-anchored arm, which is ADMITTED by "
        "`hard_never_across_difference`. Those are two different predicates, so "
        "`precision_clean` here is NOT evidence that the new arm refuses the "
        "adversarial fixture. That evidence is "
        "`tests/test_15700_unified_dedup.py`, which drives the SERVICE against the "
        "same fixture, plain and with a hostile adjudicator. Read the two "
        "together or not at all.",
        "ENTITY identity (Rung 1's `(kind, folded_name)` / `aliases[]` half in "
        "`tortoise/entity_identity.py`): every axis here is CLAIM-only, so a "
        "lane must not read `measures: exact/content-addressed resolution` as "
        "covering entity dedup.",
        "the fold RECEIPT contract (`folded_into`, `dedup_outcome`, "
        "`possible_update`), concurrency (`claim_write_lock`, #9879), and "
        "`dedup=False` reachability from the REST door (Work Units 2/4).",
        "THE CLASSIFIER'S DECISION VOCABULARY (`ADD`/`UPDATE`/`NOOP`/`MERGE`) "
        "is graded as the ladder emits it, and the ladder exports no constants "
        "to grade against. `never_across_rivals_closed` is fail-closed on it (a "
        "rival is safe ONLY on the `ADD` word, so a renamed retirement is still "
        "counted), but `unsafe_folds` / `hostile_unsafe_folds` / "
        "`contradictions_collapsed` match the two FOLD words and the ledger "
        "transcribes the SDK's own NOOP filter — so a Work Unit that RENAMES "
        "any of them must re-measure instead of reading a 0 (the "
        "`transcribed_seams` warning fires on every `--compare`).",
        "Rung 0 document fingerprinting itself: the capture block would show it "
        "as 0 extracted / 0 points / 0 model calls on a same-session re-read, "
        "which the same-URL replay already reports on today's code — so that "
        "block does not distinguish a fingerprint hit from the existing replay "
        "skip.",
    ],
    "transcribed_seams": [
        "`_ClaimLedger.ingest` still transcribes the FIVE-OUTCOME vocabulary: it "
        "branches on `DedupOutcome.NEW` / `ATTACH_SOURCE` / `NOOP` / "
        "`MERGE_ATTACHMENTS` / `SUPERSEDE` to decide what to do to its in-process "
        "ledger. The DECISION is the service's (imported, not re-implemented); "
        "what is transcribed is the ledger's own write side. A rename of an "
        "outcome changes what this file MEANS without changing the file — "
        "re-measure, do not read the old numbers.",
        "⛔ `exact_minted_id_skipped_folds` and `paraphrase_skipped_folds` are "
        "STRUCTURALLY zero after Work Unit 3, and that is not a measurement that the "
        "product improved: `sdk._extract_session_v2`'s inline NOOP filter "
        "(`reason == \"identical\"` + the `pt_` id prefix + capture provenance on "
        "the `eventId` axis) is DELETED in Work Unit 3, and this ledger's "
        "transcription of it went with it (replaced by the service call, as this "
        "entry used to instruct). The write-side proof is NOT here — it is "
        "`tests/test_15700_unified_dedup.py`, which drives the REAL capture lane "
        "and asserts a cross-URL, non-`pt_`-id fold LINKS its new Source.",
    ],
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
        "coverage": COVERAGE,
        "metrics": {},
        "verdict": {},
    }
    if extra:
        receipt.update(extra)
    receipt["metrics"] = _metrics(receipt)
    receipt["cost"] = _cost(receipt)
    receipt["verdict"] = _verdict(receipt["metrics"])
    return receipt


def _cost(receipt: dict[str, Any]) -> dict[str, Any]:
    """Model calls, REPORTED not graded.

    ⛔ A metric that can only ever be 0 or a regression is not a measurement, it
    is a trap: 0 is what the current deterministic ladder costs, and it is also
    the defect #15700 exists to fix (a paraphrase never reaches an adjudicator).
    So the counts are published here, and `--compare` does not score them. The
    `--container` figures are the only ones that are a real count of a real
    pipeline.
    """
    axes = receipt["axes"]
    capture = axes.get("capture") or {}
    return {
        # ⛔ `None`, NOT 0. The offline axes call pure production functions that
        # take an arbiter's verdict as an ARGUMENT, so this path performs no
        # adjudication call at all and there is no seam to count. Publishing 0
        # would be a self-report: it reads 0 today, 0 after Work Units 1-5, and
        # 0 on a mutant that wires adjudication in — exactly the inert figure
        # this lane was asked to fix. See `coverage.does_not_measure`.
        "offline_adjudication_calls": None,
        "capture_llm_calls": capture.get("llm_calls_total"),
        "capture_first": (capture.get("first_capture") or {}).get("llm_calls"),
        "capture_replay": (capture.get("same_url_replay") or {}).get("llm_calls"),
        "capture_cross_url": (
            (capture.get("different_url_reingest") or {}).get("llm_calls")),
        "graded": False,
        "why": (
            "0 is the DEFECT on the offline ladder (no adjudicator is consulted,"
            " so the figure is not measurable there and is published as None),"
            " and a `zero` direction would call the fix a regression while 0->0"
            " can never be an improvement. Read the capture counts; do not"
            " grade them."),
    }


def _verdict(metrics: dict[str, Any]) -> dict[str, Any]:
    """What the BASELINE number is, stated as failures rather than a score.

    ⛔ A single pass/fail here would be dishonest: the baseline is EXPECTED to
    fail axis 2, axis 4 AND axis 1's SDK-minted leg (the three-folds-skipped
    witness loss, which is why #15700 exists), while axis 3's zero is the
    property Work Units 1–5 must not lose. So the verdict names each.
    ⛔ And every GRADED metric that is red must appear in `baseline_failures`:
    this block is the machine-readable summary a before/after lane reads, so a
    red `zero` metric that no verdict field names would let the receipt read
    clean over its own failing number.
    """
    return {
        "precision_clean": (
            metrics["never_across_unsafe_folds"] == 0
            and metrics["never_across_hostile_unsafe_folds"] == 0
            and metrics["never_across_contradictions_collapsed"] == 0
            and metrics["never_across_rivals_closed"] == 0
        ),
        "recall_clean": (
            metrics["paraphrase_duplicate_points"] == 0
            and metrics["paraphrase_skipped_folds"] == 0
            # axis 1's minted-id leg loses the re-ingest's source witness when
            # the shipped handler skips the fold — the same defect as a skipped
            # paraphrase fold, on the other axis.
            and metrics["exact_minted_id_skipped_folds"] == 0
            # the SAME witness-loss guard on the primary cross-URL leg: a
            # skipped fold there loses doc-06's provenance while `point_delta`
            # stays 0 and `source_link_delta` stays nonzero.
            and metrics["exact_different_url_skipped_folds"] == 0
            and metrics["paraphrase_narrow_folded"]
            and metrics["authored_paraphrase_folded"]
        ),
        "authored_door_symmetric": metrics["authored_paraphrase_folded"],
        # ⛔ EVERY graded metric is named here when it is red — the list is the
        # machine-readable summary of a receipt, so a graded metric that no
        # entry and no `*_clean` flag ever reads is a number the summary is
        # silent about. Measured in review: `authored_exact_folded` and
        # `authored_bypass_minted` were read by NO field, so a receipt in which
        # the authored exact repeat started duplicating, or the `dedup=False`
        # bypass stopped minting, printed `baseline_failures=none` +
        # `precision_clean=True recall_clean=True`; and `paraphrase_narrow_folded`
        # reddened `recall_clean` but never appeared in the list. The class is
        # closed here rather than at each instance: the table covers
        # `METRIC_DIRECTIONS` entry for entry (`zero` red = moved off 0,
        # `higher` red = the good thing did not happen), and the test drives a
        # counterexample per metric.
        "baseline_failures": [
            name for name, value in (
                # `zero` — any move off 0 is the failure.
                ("exact_same_url_duplicate",
                 metrics["exact_same_url_point_delta"]),
                ("exact_same_url_source_link_duplicated",
                 metrics["exact_same_url_source_link_delta"]),
                ("exact_different_url_duplicate",
                 metrics["exact_different_url_point_delta"]),
                ("exact_different_url_witness_lost",
                 metrics["exact_different_url_skipped_folds"]),
                ("exact_minted_id_duplicate",
                 metrics["exact_minted_id_point_delta"]),
                ("paraphrase_not_folded", metrics["paraphrase_duplicate_points"]),
                ("paraphrase_witness_lost", metrics["paraphrase_skipped_folds"]),
                ("exact_minted_witness_lost",
                 metrics["exact_minted_id_skipped_folds"]),
                ("unsafe_fold", metrics["never_across_unsafe_folds"]),
                ("hostile_unsafe_fold",
                 metrics["never_across_hostile_unsafe_folds"]),
                ("contradiction_collapsed",
                 metrics["never_across_contradictions_collapsed"]),
                ("rival_closed_by_a_word",
                 metrics["never_across_rivals_closed"]),
                # `higher` — 0/False means the good thing did not happen.
                ("exact_different_url_source_not_attached",
                 not metrics["exact_different_url_source_link_delta"]),
                ("exact_minted_id_source_not_attached",
                 not metrics["exact_minted_id_source_link_delta"]),
                ("paraphrase_source_not_attached",
                 not metrics["paraphrase_source_attachments"]),
                ("paraphrase_narrow_not_folded",
                 not metrics["paraphrase_narrow_folded"]),
                ("authored_exact_not_folded",
                 not metrics["authored_exact_folded"]),
                ("authored_paraphrase_not_folded",
                 not metrics["authored_paraphrase_folded"]),
                ("authored_bypass_not_minted",
                 not metrics["authored_bypass_minted"]),
            ) if value
        ],
    }


def run_offline() -> dict[str, Any]:
    """Every axis, with no network, no key, no docker, no external FalkorDB.

    The ambient scrub is a CONTEXT MANAGER, so the process this was called from
    gets its environment back on every path — an in-process caller (the test
    suite, another tool) must not inherit an offline run's scrubbed environment.
    """
    with _no_ambient_backends() as removed:
        return _run_offline_body(removed)


def _run_offline_body(removed: list[str]) -> dict[str, Any]:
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
            "model_calls_made": (
                "not measured — no model seam is driven on the offline axes"),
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

    This is how the LLM-call figure becomes a MEASUREMENT rather than a claim:
    the counter sits on the object the pipeline actually calls.

    ``max_tokens`` is declared EXPLICITLY (kwarg + writable attribute) because
    the extractor introspects the adapter for it: a wrapper that only forwarded
    ``**kwargs`` made every call read as an UNBOUNDED adapter (measured warning:
    "does not accept a max_tokens kwarg ... generation is UNBOUNDED"), which
    changes the call shape from production's while claiming to measure it.
    """

    def __init__(self, inner: Any, counter: dict[str, int]) -> None:
        self._inner = inner
        self._counter = counter
        self.max_tokens = getattr(inner, "max_tokens", None)

    def complete(self, *, max_tokens: int | None = None, **kwargs: Any) -> Any:
        self._counter["calls"] += 1
        self.max_tokens = max_tokens
        return self._inner.complete(max_tokens=max_tokens, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _capture_block(sdk, *, session_id: str, text: str,
                   counter: dict[str, int]) -> dict[str, Any]:
    before = _point_count(sdk)
    before_calls = counter["calls"]
    result = sdk.ingest_knowledge(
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
    #5084 was filed about. The removal is in a ``finally``: a run that dies
    halfway must not leave the container behind, and the target check refuses
    only AFTER ``test_lane.py`` has started the container, so a refusal has to
    clean up too.
    """
    try:
        env = _resolve_container_env()
    except BaseException:
        # NOT just IsolationError: `test_lane.py uri` can raise TimeoutExpired
        # (timeout=600) with the container already started, and a leaked
        # `docker run -d` is the litter this tool's own docstring forbids.
        _down_lane_container(keep=keep_container)
        raise
    with _no_ambient_backends(also_restore=tuple(env)) as removed:
        return _run_container_body(env=env, removed=removed,
                                   keep_container=keep_container)


def _run_container_body(*, env: dict[str, str], removed: list[str],
                        keep_container: bool) -> dict[str, Any]:
    os.environ.update(env)
    cleanup: list[str] = []
    try:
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
        # `_build_session_llm_extractor`. Counting only one left a `llm 0`
        # figure on a run that plainly extracted — the exact "measured nothing,
        # reads as a pass" shape this tool exists to avoid.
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
            graph = sdk_module.TortoiseSDK(
                graph_name=f"xv15700_capture_{os.getpid()}")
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
                "embedded arm, S3 retrieval runs "
                "(extractor_v2._is_searchable_backend).",
                "The extraction model is the deterministic mock seam, so the "
                "extracted CLAIMS are the stand-in's, not a real model's — the "
                "call COUNTS are real, the extraction QUALITY is not measured.",
            ],
        }
    except BaseException:
        _down_lane_container(keep=keep_container)
        raise
    cleanup.append(_down_lane_container(keep=keep_container))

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
            "container_cleanup": cleanup[0] if cleanup else "?",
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

def _grade_zero(was: Any, now: Any) -> str:
    """Grade a ``zero``-direction metric: fully fixed, progress, or worse.

    ⛔ ``now == 0`` ALONE is the wrong test. A ``zero`` metric accepts only its
    fully-fixed value, so grading ``3 -> 1`` on the same word as ``3 -> 4``
    (``regressed``) hides the progress the before/after exists to show and calls
    a Work Unit's partial fix a regression — while grading both as
    ``improved`` would let a still-failing metric read as a fix. The two states
    are kept distinguishable, and only the first is progress that may ship.
    """
    if now == 0:
        return "improved"
    if now < was:
        return "improved-but-failing"
    return "regressed"


def _grade_higher(was: Any, now: Any) -> str:
    """Grade a ``higher`` metric: progress, but never permission while red.

    ⛔ A `higher` metric that MOVED UP is not automatically clean. 0/False is the
    "the good thing did not happen" value (`_verdict` reads it that way, and
    `compare()`'s `unchanged` arm refuses it), so `-1 -> 0` on a source-link
    delta is progress that is still red — not an improvement that may ship.
    This is the third status the class needed: `zero` had `_grade_zero`,
    `unchanged` re-read the red predicate, and this arm accepted `now > was`
    alone. Measured in review: a crafted BEFORE of `-1` against a clean AFTER of
    `0` certified `safe=True`, exit 0, over an AFTER receipt whose own verdict
    said `paraphrase_source_not_attached`.
    """
    if now <= was:
        return "regressed"
    return "improved" if now else "improved-but-failing"


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Grade ``after`` against ``before``, per metric, in its own direction.

    A metric with no recorded direction is reported ``ungraded`` rather than
    assumed to improve — the failure mode a "score went up" summary hides.

    ``safe`` is the only field a merge gate should read, and it is FALSE while
    ANY graded metric is still red in the AFTER receipt — under ANY status name:
    ``regressed``, ``improved-but-failing`` (progress that has not arrived), and
    ``unchanged`` (a metric that never moved but is still red). Red is read in
    the metric's own direction: a ``zero`` metric off 0, a ``higher`` metric at
    0/False (the good thing did not happen). A partial improvement on a
    precision metric is REPORTED as ``improved-but-failing`` and is never
    permission: the receipt whose own verdict says ``precision_clean=False``
    cannot be certified by a comparison that watched the number fall — or by one
    that watched it stand still, on either half of the surface.
    """
    b = before.get("metrics") or {}
    a = after.get("metrics") or {}
    rows = []
    regressions = []
    improvements = []
    still_failing: list[str] = []
    ungraded_direction: list[str] = []
    not_gradable: list[str] = []
    warnings: list[str] = []
    ungraded_orderable: list[str] = []
    for name in sorted(set(b) | set(a)):
        was, now = b.get(name), a.get(name)
        direction = METRIC_DIRECTIONS.get(name, "ungraded")
        # ⛔ A metric the BEFORE receipt carried and the AFTER one does not is a
        # REGRESSION, never "ungraded": a refactor that renames or drops a
        # recall metric would otherwise pass this gate silently, while the same
        # removal on a `zero` metric reds. Disappearance cannot be a success.
        if name in b and name not in a:
            status = "regressed"
            warnings.append(f"{name}: present before, ABSENT after")
        elif name in a and name not in b:
            # ⛔ A metric the BEFORE receipt never carried has no baseline — but a
            # `zero` metric can still be graded on its own value, and MUST be:
            # measured in review, an after-receipt with 9 rivals superseded
            # graded `new` and the comparison said `safe=True` while that
            # receipt's own verdict said `precision_clean=False`. A missing
            # baseline is not permission.
            if direction == "zero":
                status = "regressed" if now != 0 else "unchanged"
                warnings.append(
                    f"{name}: no baseline in BEFORE — graded on its own value "
                    f"({now})")
            else:
                # ⛔ NOT a pass. "Cannot be graded" is a REFUSAL in the `zero`
                # arm above and in the not-orderable arm below, so it is one
                # here: an AFTER-only `higher` metric compared `safe` while the
                # AFTER receipt's own verdict said `recall_clean=False`, which
                # is the same false PASS those arms exist to prevent.
                status = "new"
                warnings.append(
                    f"{name}: no baseline in BEFORE — a `higher` metric cannot "
                    "be graded without one")
                not_gradable.append(name)
        elif was == now:
            # ⛔ EQUALITY IS NOT GRADABILITY EITHER. A `higher` metric reading
            # `None` (this tool's own "not measured" sentinel) or a list on BOTH
            # sides is "unchanged" — and would certify `safe=True` with nothing
            # graded, the "measured nothing, reads as a pass" shape. A bool is an
            # int subclass, so the `authored_*` metrics still grade.
            if direction in ("zero", "higher") and not isinstance(was, (int, float)):
                status = "ungraded"
                ungraded_orderable.append(name)
                warnings.append(f"{name}: value is not a number")
            else:
                # ⛔ "Unchanged" is NOT permission — on EITHER direction. The
                # AFTER receipt still carries the failing value, so its OWN
                # verdict says it is red; certifying that comparison `safe` is
                # the same false PASS the no-baseline branch below closes,
                # reached by the quietest route (a Work Unit that touches
                # nothing). The status stays honest about the delta — nothing
                # moved — while `safe` refuses to bless an instrument that is
                # still red.
                # ⛔ This arm used to read `direction == "zero"`, so an
                # UNCHANGED *failing* `higher` metric was indistinguishable
                # from a clean one: measured in review, an AFTER receipt whose
                # own verdict said `recall_clean=False` (paraphrase never
                # folds, through the narrow pair AND the authored door) graded
                # `safe=True`, exit 0 — the exact false PASS this branch exists
                # to refuse, on the other half of the surface. `zero` is red
                # when it moved off 0; `higher` is red when the good thing has
                # not happened (0/False) — the same predicate `_verdict` uses.
                status = "unchanged"
                if direction in ("zero", "higher"):
                    red = (now != 0) if direction == "zero" else not now
                    if red:
                        still_failing.append(name)
        elif isinstance(was, (int, float)) and isinstance(now, (int, float)) \
                and not isinstance(was, bool) and not isinstance(now, bool):
            # Numeric promotion (int -> float) is not a regression; only a
            # NON-numeric type change is, because it means the same key now
            # measures something else.
            if direction == "zero":
                status = _grade_zero(was, now)
            elif direction == "higher":
                # Two numbers always compare: the non-orderable case (a
                # structured value) cannot reach this arm, and is refused below
                # with `ungraded_orderable` so it reads as a non-comparison.
                status = _grade_higher(was, now)
            else:
                status = "ungraded"
        elif type(was) is not type(now):
            status = "regressed"
            warnings.append(
                f"{name}: type changed {type(was).__name__} -> "
                f"{type(now).__name__}")
        elif not isinstance(was, bool):
            # ⛔ Same type, NOT bool, and not numeric (the numeric arm above took
            # every int/float). A string or a list is not the number the metric
            # MEANS, so it is not gradable: `"10" -> "9"` on a `higher` metric
            # used to grade `improved` and report `safe=True` while `"9" ->
            # "10"` was a false BLOCK from the same comparison — both sides of
            # the same defect. Refused, like every other ungradable state.
            status = "ungraded"
            ungraded_orderable.append(name)
            warnings.append(f"{name}: value is not a number")
        elif direction == "zero":
            status = _grade_zero(was, now)
        elif direction == "higher":
            status = _grade_higher(was, now)
        else:
            status = "ungraded"
        if direction == "ungraded":
            ungraded_direction.append(name)
        row = {"metric": name, "before": was, "after": now,
               "direction": direction, "status": status}
        rows.append(row)
        if status == "regressed":
            regressions.append(name)
        elif status == "improved":
            improvements.append(name)
        elif status == "improved-but-failing":
            still_failing.append(name)
    # ── comparability: two receipts from different instruments are not a
    # before/after, however clean the table looks. A mismatch makes `safe`
    # FALSE (the one direction that cannot be a false PASS) and says why.
    problems = []
    # ⛔ AN EMPTY SURFACE IS NOT A CLEAN ONE. With no metric in either receipt
    # nothing was compared, and `not regressions and not still_failing and not
    # problems` would then read `safe=True`. The CLI refuses a file with no
    # `metrics` object at all (that is the "two stored comparison reports"
    # mistake, exit 2), so this is the last-resort in-process guard for what is
    # left: a receipt whose `metrics` object is EMPTY on both sides — and for a
    # caller that imports `compare()` directly. Everywhere else this tool fails
    # closed on absence (a dropped metric is a regression); so does this.
    if not rows:
        problems.append("no metric in either receipt — nothing was compared")
    # ⛔ ABSENT FROM BOTH SIDES IS NOT "NOT APPLICABLE". `rows` is built from
    # `set(b) | set(a)`, so a graded metric that NEITHER receipt carries lands
    # in no row, no warning and no refusal — measured in review, a pair carrying
    # the full v3 key set MINUS `never_across_rivals_closed` printed
    # `safe=True comparable=True` and exited 0, with that precision guard in no
    # row and no refusal. The comment above says "everywhere else this tool
    # fails closed on absence"; this is the one place it did not. `compare()`
    # knows the graded surface exactly (`METRIC_DIRECTIONS`), so it requires the
    # AFTER receipt to carry all of it: an AFTER that did not measure a metric
    # cannot be evidence that the metric is fine. (Tool-produced receipts are
    # complete — the schema is compared above, so this arm is for a trimmed or
    # caller-built receipt.)
    missing_after = sorted(set(METRIC_DIRECTIONS) - set(a))
    if missing_after:
        problems.append(
            "the AFTER receipt does not carry the graded metric surface — "
            "NOTHING was measured for: " + ", ".join(missing_after))
    # ⛔ ABSENT-ON-BOTH-SIDES IS NOT "SAME INSTRUMENT". These three fields used
    # `.get() != .get()`, and `None != None` is False — so two files carrying
    # ONLY `metrics` compared `comparable=True, safe=True`, exit 0 (measured in
    # review: `main(["--compare", a, b, "--quiet"]) == 0` on two bare files,
    # while the same pair with the fields on ONE side correctly exits 3). A lane
    # could make `--compare … && echo improved` pass by stripping the very
    # fields that show the receipts are incomparable. Absence is a REFUSAL, like
    # every other absence in this file; a MISMATCH is the original refusal.
    for field in ("tool", "schema_version", "mode"):
        was, now = before.get(field), after.get(field)
        if was is None or now is None:
            side = "BEFORE" if was is None else "AFTER"
            problems.append(
                f"the {side} receipt carries no `{field}` — two measurements "
                "with no instrument identity are not a before/after")
        elif was != now:
            problems.append(f"{field} {was} -> {now}")
    for name in not_gradable:
        problems.append(f"{name}: not gradable (no baseline in BEFORE)")
    if ungraded_direction:
        # ⛔ A metric with no recorded direction was never GRADED — it is a row
        # in the table and nothing more. `safe` is computed from the graded
        # lists, so without this the receipt certifies a comparison in which
        # nothing was graded (measured: `metrics: {"mystery": 1}` vs
        # `{"mystery": 5}` reported `safe=True`, exit 0). It is also the route a
        # future metric takes if `_metrics()` grows a key that
        # `METRIC_DIRECTIONS` does not — the two are hand-maintained literals.
        problems.append(
            "metric(s) with no recorded direction — NOTHING was graded for "
            "them: " + ", ".join(sorted(ungraded_direction)))
    if ungraded_orderable:
        # A metric BOTH receipts carry but neither can be graded on is not a
        # clean comparison: refusing it is the fail-closed direction (the same
        # one the instrument-mismatch check takes).
        problems.append(
            "metric(s) present in both receipts but not gradable: "
            + ", ".join(sorted(ungraded_orderable)))
    dirty_before = (before.get("head") or {}).get("dirty")
    if dirty_before is None:
        warnings.append(
            "the BEFORE receipt records NO tree state (`head.dirty` is null) — "
            "its numbers cannot be attributed to a clean commit")
    elif dirty_before:
        warnings.append(
            "the BEFORE receipt was measured on a DIRTY tree — its numbers "
            "describe uncommitted content")
    # ⛔ The AFTER half is the one carrying the CLAIMED improvement, so a dirty
    # AFTER is the more dangerous of the two: the comparison then certifies an
    # improvement that may not exist at the commit it names, and the render used
    # to print `abc123 -> abc123` with nothing saying the second measurement was
    # uncommitted. Warned (not refused), like its BEFORE sibling — the numbers
    # are still a real measurement, of a tree that is not the commit.
    dirty_after = (after.get("head") or {}).get("dirty")
    if dirty_after is None:
        warnings.append(
            "the AFTER receipt records NO tree state (`head.dirty` is null — "
            "git could not answer when it was measured) — the improvement it "
            "reports cannot be attributed to the commit it names")
    elif dirty_after:
        warnings.append(
            "the AFTER receipt was measured on a DIRTY tree — the numbers this "
            "comparison grades describe uncommitted content, so an improvement "
            "may not exist at the commit it names")
    # ⛔ The instrument's own blind spots must reach the surface the next lane
    # reads. A transcribed seam is the sharpest case: deleting the gate it
    # transcribes leaves this tool reporting the OLD gate's behaviour, so a
    # `--compare` that says "no change" is telling the truth about the tool and
    # a lie about the product.
    for seam in (after.get("coverage") or {}).get("transcribed_seams") or []:
        warnings.append(f"TRANSCRIBED SEAM in the measurement: {seam}")

    return {
        "tool": TOOL,
        "comparison": True,
        "before": {"mode": before.get("mode"),
                   "commit": (before.get("head") or {}).get("commit"),
                   "dirty": dirty_before},
        "after": {"mode": after.get("mode"),
                  "commit": (after.get("head") or {}).get("commit"),
                  "dirty": (after.get("head") or {}).get("dirty")},
        "rows": rows,
        "improvements": improvements,
        "regressions": regressions,
        # A `zero` metric that has NOT reached 0, and a `higher` metric whose
        # good thing did not happen, that this comparison did not fix: reported,
        # and never counted as an improvement that may ship.
        "still_failing": still_failing,
        "warnings": warnings,
        "comparable": not problems,
        "comparisons_refused": problems,
        "safe": not regressions and not still_failing and not problems,
    }


# ── Rendering ───────────────────────────────────────────────────────────────

def _skipped_note(skipped: int) -> str:
    """The witness-loss note, stated ONLY when there is a loss to state.

    It used to be unconditional, so a receipt with `0` skipped folds still read
    "0 fold(s) skipped → witness lost" — a green number carrying a red
    consequence, which is the shape a reader quotes.
    """
    if skipped:
        return f"{skipped} fold(s) skipped → witness lost"
    return "no fold skipped"


def render_summary(receipt: dict[str, Any]) -> str:
    m = receipt["metrics"]
    v = receipt["verdict"]
    head = receipt.get("head") or {}
    offline_calls = receipt["cost"]["offline_adjudication_calls"]
    if head.get("dirty") is None:
        head_marker = " (tree state unknown)"
    else:
        head_marker = " (dirty tree)" if head.get("dirty") else ""
    lines = [
        f"#15700 WU0 — re-ingest dedup baseline · mode={receipt['mode']} · "
        f"head={(head.get('commit') or '?')[:12]}{head_marker}",
        "",
        "| axis | metric | value |",
        "|---|---|---|",
        f"| 1 exact (same URL) | point delta | {m['exact_same_url_point_delta']} |",
        f"| 1 exact (same URL) | source-link delta | "
        f"{m['exact_same_url_source_link_delta']} |",
        f"| 1 exact (other URL, SDK-minted id) | source-link delta | "
        f"{m['exact_minted_id_source_link_delta']} "
        f"({_skipped_note(m['exact_minted_id_skipped_folds'])}) |",
        f"| 1 exact (other URL) | point delta | "
        f"{m['exact_different_url_point_delta']} |",
        f"| 1 exact (other URL) | source-link delta | "
        f"{m['exact_different_url_source_link_delta']} "
        f"({_skipped_note(m['exact_different_url_skipped_folds'])}) |",
        f"| 2 paraphrase | duplicate points | "
        f"{m['paraphrase_duplicate_points']} |",
        f"| 2 paraphrase | source attachments | "
        f"{m['paraphrase_source_attachments']} |",
        f"| 2 paraphrase | folds SKIPPED (witness lost) | "
        f"{m['paraphrase_skipped_folds']} |",
        f"| 2 paraphrase (narrow) | folded | {m['paraphrase_narrow_folded']} |",
        f"| 3 never-across | unsafe folds | {m['never_across_unsafe_folds']} |",
        f"| 3 never-across | unsafe folds (hostile arbiter) | "
        f"{m['never_across_hostile_unsafe_folds']} |",
        f"| 3 never-across | contradictions collapsed | "
        f"{m['never_across_contradictions_collapsed']} |",
        f"| 3 never-across | rivals closed (any word) | "
        f"{m['never_across_rivals_closed']} |",
        f"| 4 authored | exact folded | {m['authored_exact_folded']} |",
        f"| 4 authored | paraphrase folded | {m['authored_paraphrase_folded']} |",
        f"| 4 authored | dedup=False minted | {m['authored_bypass_minted']} |",
        "",
        f"cost (ungraded): adjudication calls "
        f"{offline_calls if offline_calls is not None else 'not measured (no seam on the offline axes)'}"
        f"{' · capture calls ' + str(receipt['cost']['capture_llm_calls']) if receipt['cost']['capture_llm_calls'] is not None else ''}",
        f"blind spots: {len(receipt['coverage']['does_not_measure'])} — "
        "see receipt.coverage",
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


def _side_label(side: dict[str, Any]) -> str:
    """``<commit12> (dirty tree)`` — the marker a comparison header must carry.

    ⛔ A comparison between two measurements of DIFFERENT trees is not the
    before/after it appears to be, and the header is where a reader sees it: an
    AFTER measured on a dirty worktree used to render as
    ``abc123 -> abc123`` with nothing saying the second number is uncommitted.
    """
    commit = (side.get("commit") or "?")[:12]
    if side.get("dirty") is None:
        return f"{commit} (tree state unknown)"
    return f"{commit} (dirty tree)" if side.get("dirty") else commit


def render_comparison(result: dict[str, Any]) -> str:
    lines = [
        f"#15700 WU0 — before → after "
        f"({_side_label(result['before'])} → "
        f"{_side_label(result['after'])})",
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
        f"safe={result['safe']}  comparable={result['comparable']}  "
        f"improvements={len(result['improvements'])}  "
        f"still_failing={result.get('still_failing') or 'none'}  "
        f"regressions={result['regressions'] or 'none'}",
    ]
    for problem in result.get("comparisons_refused") or []:
        lines.append(f"  REFUSED TO COMPARE: {problem}")
    for warning in result.get("warnings") or []:
        lines.append(f"  warning: {warning}")
    return "\n".join(lines)


# ── CLI ─────────────────────────────────────────────────────────────────────

def _default_receipt_path(mode: str) -> Path:
    """A receipt path that cannot be shared with a peer lane (#729's class).

    ``/tmp/15700-reingest-baseline.json`` was a single box-wide name: every
    worktree overwrote it, so a later `--compare` could grade another lane's
    receipt at another commit without noticing. The directory is keyed by the
    WORKTREE (``--absolute-git-dir`` is worktree-unique) and the file by mode.
    """
    key = _git_dir_key()
    return Path(tempfile.gettempdir()) / f"pi-15700-receipt-{key}" / f"{mode}.json"


def _git_dir_key() -> str:
    """A key that is unique per WORKTREE even when git cannot answer.

    ⛔ Not a shared literal. The `"nogit"` fallback (the state this file taught
    itself to report as ``None``) gave EVERY worktree on the box the same
    ``/tmp/pi-15700-receipt-nogit/<mode>.json``, which is exactly the #729
    collision the per-worktree path exists to prevent — and it compounds,
    because both receipts then carry ``dirty: None`` (a warning, not a refusal),
    so a cross-lane comparison is graded ``safe``. The worktree PATH is unique
    per checkout, so it is the honest key when git is silent.
    """
    digest = _git("rev-parse", "--absolute-git-dir") or str(REPO_ROOT)
    import hashlib

    return hashlib.sha256(digest.encode("utf-8")).hexdigest()[:12]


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
                         "$TMPDIR/pi-15700-receipt-<worktree-key>/<mode>.json, "
                         "per-worktree so two lanes cannot overwrite each other)")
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
        # ⛔ VALID JSON IS NOT A RECEIPT. `compare()` reads `metrics` as a
        # mapping, so `{"metrics": [1, 2]}` used to traceback out of here with
        # exit 1 — which the contract above assigns to "the run itself broke" —
        # while the honest answer is "these files are not receipts" (exit 2).
        for side, loaded in (("BEFORE", before), ("AFTER", after)):
            if not isinstance(loaded, dict) or not isinstance(
                    loaded.get("metrics"), dict):
                print(
                    f"REFUSED: the {side} file is not a receipt (`metrics` must "
                    "be an object of metric -> value)", file=sys.stderr)
                return 2
            # ⛔ Every field `compare()` DEREFERENCES, not just `metrics`. A
            # string `head` or a list `coverage` raised AttributeError out of
            # here — exit 1, and (before the write path was guarded) with no
            # `BROKEN:` line either — while the honest answer is still "that
            # file is not a receipt" (2). Absent is legal: the tests' crafted
            # receipts carry neither.
            for key in ("head", "coverage"):
                value = loaded.get(key)
                if value is not None and not isinstance(value, dict):
                    print(
                        f"REFUSED: the {side} file's `{key}` is not an object",
                        file=sys.stderr)
                    return 2
            # ⛔ …down to the field the RENDERER dereferences: the comparison
            # header slices `head.commit`, so a number/list/object there raised
            # out of `main()` after the gate had admitted the file.
            commit = (loaded.get("head") or {}).get("commit")
            if commit is not None and not isinstance(commit, str):
                print(f"REFUSED: the {side} file's `head.commit` is not a "
                      "string", file=sys.stderr)
                return 2
            # …and the one field `compare()` ITERATES (`for seam in …`): a
            # scalar there raised `TypeError: 'int' object is not iterable` out
            # of `main()` with no `BROKEN:` line.
            seams = (loaded.get("coverage") or {}).get("transcribed_seams")
            if seams is not None and not isinstance(seams, list):
                print(f"REFUSED: the {side} file's "
                      "`coverage.transcribed_seams` is not a list",
                      file=sys.stderr)
                return 2
        result = compare(before, after)
        if not args.quiet and args.json != "-":
            print(render_comparison(result))
        if args.json:
            try:
                _write_json(result, args.json)
            except Exception as exc:  # the contract, not a guess
                print(f"BROKEN: cannot write {args.json}: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                return 1
        # 0 is the MEASUREMENT contract ("a baseline failure is still a
        # measurement"); this branch GRADES, so an unsafe comparison is a
        # non-zero verdict — a lane scripting `--compare … && echo improved`
        # must not read a spent precision guard as success.
        return 0 if result["safe"] else 3

    try:
        receipt = (run_container(keep_container=args.keep_container)
                   if args.container else run_offline())
    except IsolationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"BROKEN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    target = args.json or str(_default_receipt_path(receipt["mode"]))
    # The write is part of the run: an unwritable target used to escape as a
    # traceback with exit 1 and no `BROKEN:` line, which the exit-code contract
    # above says is the marker of an exit-1 run.
    try:
        _write_json(receipt, target)
    except Exception as exc:  # the contract, not a guess
        print(f"BROKEN: cannot write {target}: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    # `--json -` means "the receipt IS stdout": a summary table appended after
    # the JSON makes it unparseable, so both renders are suppressed there.
    if not args.quiet and target != "-":
        print(render_summary(receipt))
        print(f"\nreceipt: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
