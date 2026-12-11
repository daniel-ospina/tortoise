#!/usr/bin/env python3
"""#15857 — the `:GraphEvent` cutover's operator instrument: `verify`, `backfill`, `strip`.

WHAT THE THREE VERBS ARE FOR, in the order an operator runs them:

    verify    does `public.graph_event` PROVABLY hold every `:GraphEvent` row?
    backfill  write the rows it does not hold, using the record's own INSERT
              (`ON CONFLICT (org_id, graph_id, event_id) DO NOTHING`)
    strip     delete the graph's `:GraphEvent` nodes, once `verify` says the
              record is the authority

⛔ THE CENSUS IS THE PRECONDITION, NOT THE EXERCISE. `strip` refuses unless a
SAME-PROCESS `event_record.compare()` proves coverage at the moment it runs — the
falsifier `#15857`'s plan calls (a). A strip that trusted a census taken minutes
ago is how the graph's only copy of an event is deleted: the two stores are
written by different paths, so "it was covered when I looked" is a claim about a
past population. `backfill` is the verb that REPAIRS a shortfall, so it writes
first and re-censuses afterwards, refusing (exit 1) if the record still does not
cover the graph once the writes have landed. `verify` is the same measurement, as
a verb.

A PREVIEW IS THE DEFAULT FOR `backfill`. There is no `--dry-run`: the ABSENCE of
`--execute` is the preview, the same contract `tools/strip_graph_entity_vectors.py`
carries, so the plan an operator reads and the plan the execution re-derives are
one artefact.

`strip` IS DIGEST-BOUND AND TWO-STEP (`--plan`, then `--execute
--confirm-plan-digest <sha256>`), for the same reason and with the same refusal
ladder: the authority to delete an exact set of rows is a reviewed artefact, and
a plan file is not an approval — copying one is trivial. Refusals are exit 2 with
ZERO writes; the one exception is named at the call site (a delete that raises
MID-RUN, where earlier batches are already gone).

⛔ `:GraphEventMeta` IS NEVER TOUCHED. It carries `last_seq`/`first_seq`, and
`#12894` establishes it is not part of the feed — deleting it would reset the
allocator and re-mint `seq`s that existing subscribers hold as cursors. The strip
matches `(:GraphEvent)` only, and that is an invariant of the population, not of
the loop.

`seq` IS NOT UNIQUE — only `event_id` is (`event_store.py`, the `seq` index is
plain). Every walk here is keyset-paged by the composite `(seq, event_id)` and
proves it reached the end against the label's own count, because a `seq > last`
cursor SKIPS a duplicated boundary `seq` and a partial read reported as a verdict
is the false PASS this tool exists to prevent.

EXIT CODES (the repo's convention — a read that could not run is NOT a verdict):

    0   the measurement or the execution succeeded (`verify`: the record PROVABLY
        covers the graph — `covered`, or the RETENTION reading (`short` whose
        extra rows are all record-only, i.e. every graph row is present at its
        own `seq`), judged by the SAME predicate the runtime gate uses
        (`event_record.record_covers`) — or the graph holds no rows, so there is
        nothing to cover)
    1   `verify` / `backfill`: the record does NOT cover the graph (a produced
        verdict) — `verify`'s census, or `backfill`'s census taken AFTER its
        writes landed. ⛔ A `backfill` PREVIEW is exit 0 even when that census is
        short: it wrote nothing, and its output IS the plan (`#15857` review, note),
        so a `verify || backfill` wire is not told the backfill failed
    2   REFUSED / no verdict: a store could not be read, a precondition failed,
        the plan was stale or edited, or the target is not `record_only`.

`SystemExit(2)` is raised from `main()`, never a bare exception: an uncaught
error leaves Python's default exit 1, which `verify` uses for a PRODUCED
`not covered` — the two must not collide (#9551).
"""
# ⛔ THE 3.12 GUARD IS THE FIRST STATEMENT, before any other import (#5128): a
# tool that touches a 3.11+ stdlib name on an older interpreter dies with an
# UNATTRIBUTED error, which reads as "this tool is broken" rather than "your
# python is too old". Exit 2, never 1 — a version refusal is not a verdict.
import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    print(
        "tools/graphevent_cutover.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/graphevent_cutover.py`",
        file=sys.stderr,
    )
    raise SystemExit(2)

import argparse
import hashlib
import json
import os
import sys as _sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# The graph-side handle and the absent-graph refusal are `tools/graphevent_home`'s:
# ONE bounded raw client for both `#13094` instruments (`#8118` — an unbounded
# `recv()` against a stalled engine parks the process forever), and ONE
# `GRAPH.LIST` guard, because a Cypher read against a graph the server does not
# hold CREATES it (measured, `#11113`).
_sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.graphevent_home import (
    _graph_connection,
    _require_graph,
)
from tortoise import event_record, event_store

#: The plan file's own `tool` field. A plan written by anything else is refused
#: (#13098's `strip_graph_entity_vectors` carries the same rule for its own plan).
PLAN_TOOL = "tools.graphevent_cutover.py"

#: How many `:GraphEvent` nodes one `DETACH DELETE` statement removes. The same
#: batch shape `event_store.purge_expired` uses, for the same reason: an unbounded
#: delete on a large label holds one transaction open over the whole population.
DELETE_BATCH = 10_000


class CutoverRefused(RuntimeError):
    """A precondition did not hold — nothing was written."""


# ── the graph side ─────────────────────────────────────────────────────────

def graph_event_rows(db, graph: str, batch: int = 2000) -> list[dict[str, Any]]:
    """Every `:GraphEvent` row of ``graph``, as ``{seq, ts, type, event_id, payload}``.

    The FIVE properties the record mirrors, because `backfill` must preserve them
    (`(seq, ts, type, event_id, payload)` is the record's INSERT) — the census's
    `compare()` needs only three of them and ignores the rest.

    ⛔ COMPOSITE `(seq, event_id)` CURSOR + a completeness count, and both halves
    are load-bearing:

    * `seq` is NOT unique, and FalkorDB orders a duplicated pair by insertion, so a
      strict `seq > last` page SKIPS the rest of a duplicated `seq` group. The
      cursor is `seq > a OR (seq = a AND event_id > e)` with the sort
      `seq, event_id`, so a duplicated `seq` is walked one `event_id` at a time.
    * `seq` is not guaranteed to be an integer (a hand-written `3.5` is a measured
      shape), so the cursor keeps the value the SERVER returned — an `int()` cast
      would loop forever.
    * a page that adds no new row is a NAMED refusal rather than a truncated read,
      and the final `len(rows) >= count(e)` check is what proves the walk reached
      the end of the population. A census over part of a feed certifies holes it
      never looked at.
    * ⛔ THE COMPARISON IS `len(rows) < total`, NOT `!=` (`#15857` review, P2). The
      count is taken BEFORE the walk and the cursor is ASC, so a row appended while
      the walk runs is REACHED — `len(rows)` then exceeds the pre-count and every
      verb refused with a false diagnosis ("the remaining rows are unreachable by
      this cursor") on the one rung a cutover is meaningful on, where the graph is
      still a write home. It is the same polarity `event_record.compare` states at
      its own `graph_total` check: a walk that saw MORE than the count walked every
      row the count knew about, plus rows that arrived after it.
    """
    _require_graph(db, graph)
    g = db.select_graph(graph)
    # ⛔ THE COUNT COMES FROM `event_store` (#15857): `graph_event_count` is the
    # coverage gate's own O(1) read, and it is `ro_query` — a READ must not be the
    # verb that CREATES the store it was asked to measure.
    total = event_store.graph_event_count(g)
    rows: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    after: Any = None
    last_id = ""
    while True:
        # ⛔ `ro_query` (GRAPH.RO_QUERY) FOR BOTH PAGES: this is a census, and
        # `query` is GRAPH.QUERY — the verb that creates the named graph when it
        # does not exist. Same rule `event_store.graph_events_for_compare` states
        # at its own read boundary.
        if after is None:
            page = g.ro_query(
                "MATCH (e:GraphEvent) "
                "RETURN e.seq, e.ts, e.type, e.event_id, e.payload "
                "ORDER BY e.seq ASC, e.event_id ASC LIMIT $limit",
                params={"limit": batch},
            ).result_set
        else:
            page = g.ro_query(
                "MATCH (e:GraphEvent) "
                "WHERE e.seq > $after OR (e.seq = $after AND e.event_id > $last_id) "
                "RETURN e.seq, e.ts, e.type, e.event_id, e.payload "
                "ORDER BY e.seq ASC, e.event_id ASC LIMIT $limit",
                params={"after": after, "last_id": last_id, "limit": batch},
            ).result_set
        if not page:
            break
        added = 0
        for seq, ts, type_, event_id, payload in page:
            key = (seq, event_id)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"seq": seq, "ts": ts, "type": str(type_ or ""),
                         "event_id": event_id, "payload": payload})
            added += 1
        cursor_seq, cursor_id = page[-1][0], page[-1][3]
        if not isinstance(cursor_id, str) or not cursor_id:
            raise CutoverRefused(
                f"the row at seq {cursor_seq!r} carries no STRING `event_id`, so "
                "the composite cursor cannot advance past it — a partial read is "
                "not a verdict, so none is produced")
        if not added:
            raise CutoverRefused(
                f"the feed could not be paged past seq {cursor_seq!r}: this page "
                "added no new row, so the rest of the population is unreachable")
        after, last_id = cursor_seq, cursor_id
    if len(rows) < total:
        raise CutoverRefused(
            f"the label holds {total} row(s) but the cursor reached only "
            f"{len(rows)}: the remaining rows are unreachable by this cursor. A "
            "partial read is not a verdict, so none is produced")
    return rows


# ── the record side ────────────────────────────────────────────────────────

def _record_connection(record_dsn: str, org_id: str):
    try:
        import psycopg2
    except ModuleNotFoundError as exc:  # pragma: no cover — environment, not code
        raise CutoverRefused(
            "psycopg2 is not installed, so the record side cannot be read: "
            "`uv sync --extra postgres` (or `pip install psycopg2-binary`). "
            "NO VERDICT was produced.") from exc
    conn = psycopg2.connect(record_dsn)
    from tortoise.record_projection import scope_connection

    scope_connection(conn, org_id)
    return conn


def _census(graph_rows: list[dict[str, Any]],
            record_rows: Iterable[Mapping[str, Any]],
            graph_total: int) -> dict[str, Any]:
    """`event_record.compare()` over the two populations — the ONE census.

    ⛔ Not a second implementation, and not a count/`max_seq` shortcut: the
    retention-masked mirror hole (graph `{2,3,4,5}` against record `{1,2,4,5}`)
    has EQUAL counts and EQUAL `max_seq`, so only the per-`event_id` coordinate
    pairing `compare()` does can see it.
    """
    return event_record.compare(graph_rows, record_rows,
                                graph_total=graph_total)


def _census_stream(args, graph_rows):
    """The census over the record, STREAMED, plus the graph ids the record held.

    ⛔ THE RECORD IS STREAMED, NOT MATERIALISED — the same reason the runtime gate
    is (`#15857` review, P2). `public.graph_event` is append-only and untruncated
    while the graph is trimmed, so the tenant this instrument exists for is exactly
    the one whose record is larger than the store's cap; materialising it made the
    REMEDY need O(record) dicts (hundreds of MB to GB) in `verify`/`backfill`/
    `strip --plan` before a single write. `record_coverage_rows_iter` keeps only the
    rows the graph needs, so memory is O(graph).

    The held-id set falls out of the SAME pass, so `backfill` needs no second scan
    of the record to work out what is missing.
    """
    graph_ids = {row.get("event_id") for row in graph_rows}
    held: set[str] = set()
    conn = _record_connection(args.record_dsn, args.org_id)
    try:
        def record_rows():
            for row in event_record.record_coverage_rows_iter(
                    conn, org_id=args.org_id, graph_id=args.graph_id):
                event_id = row.get("event_id")
                if event_id in graph_ids:
                    held.add(event_id)
                yield row

        return _census(graph_rows, record_rows(), len(graph_rows)), held
    finally:
        conn.close()


def _open(args):
    """The GRAPH side. The record side is streamed by :func:`_census_stream`."""
    db = _graph_connection(args.graph_uri)
    return db, graph_event_rows(db, args.graph)


# ── verify ─────────────────────────────────────────────────────────────────

def _report(verdict: dict[str, Any]) -> None:
    print(json.dumps(verdict, indent=2, default=str))


# ── backfill ───────────────────────────────────────────────────────────────

def _missing_rows(graph_rows, held: set[str]) -> list[dict[str, Any]]:
    """The graph rows the record does not hold, by `event_id` — the backfill set.

    ⛔ KEYED ON `event_id`, not on `seq`: `event_id` is the record's PRIMARY KEY
    and the store's identity, so a row that is present at the WRONG `seq` is not
    "missing" — it is REORDERED, and `compare()` refuses that tenant. Rewriting it
    here would launder a permuted backfill into a `covered` verdict, which is the
    exact defect `compare()`'s per-row pairing exists to catch.

    ``held`` is the set the census pass already collected (bounded by the GRAPH's
    id set, never by the record's length — see :func:`_census_stream`).
    """
    return [row for row in graph_rows if row.get("event_id") not in held]


def _payload_of(row: dict[str, Any]) -> Any:
    """The graph stores `payload` as JSON TEXT; the record's column is `jsonb`.

    ⛔ AN UNPARSEABLE PAYLOAD IS REFUSED, NEVER REPLACED (`#15857` review, P2).
    Returning `{}` here would write a DIFFERENT row than the graph holds, and
    `compare()` never compares payloads — so the census would certify `covered`, the
    strip would delete the graph's only copy, and the re-run would be a no-op
    (`ON CONFLICT DO NOTHING`). The serving reader passes the value through
    unchanged (`event_record._feed_payload`), so `{}` is also a shape no reader ever
    produces. `_refuse_unparseable_payloads` runs before the first write; this is the
    same refusal at the point of use, so no future caller can launder one.

    ⛔ AN ABSENT PAYLOAD IS COPIED AS ABSENT, NEVER INVENTED AS `{}` (`#15857`
    review, P2). `raw is None` means the node carries no `payload` property, which
    the reader serves as `None` (`event_record._feed_payload` passes a non-string
    through) — so `{}` would be a DIFFERENT value under the same argument that makes
    an unparseable one a refusal. jsonb stores it as JSON `null` and the feed reads
    back `None`, i.e. the same wire value the graph served.
    """
    raw = row.get("payload")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CutoverRefused(
                f"event_id={row.get('event_id')!r} carries a `payload` that is not "
                "JSON text, so it cannot be copied into the record without "
                "inventing a different row") from exc
    return raw


def _refuse_unparseable_payloads(missing: list[dict[str, Any]]) -> None:
    """REFUSE the whole backfill on a `payload` the record cannot reproduce.

    ⛔ NOTHING IS WRITTEN BEFORE THIS RUNS (`#15857` review, P2). A graph row whose
    `payload` is not JSON text is a shape the MIRROR never produces (it copies the
    graph's own cell) but the store admits — and `compare()` does not compare
    payloads, so copying `{}` instead would certify a coverage the record does not
    have, after which `strip` deletes the only real copy. Same rule as the
    fractional-`seq` guard: refuse the population, do not skip the row.
    """
    bad = [row for row in missing
           if isinstance(row.get("payload"), str) and _payload_unparseable(row)]
    if bad:
        raise CutoverRefused(
            f"{len(bad)} row(s) carry a `payload` that is not JSON text — copying "
            "it would write a DIFFERENT row than the graph holds, and the census "
            "never compares payloads, so the strip would then delete the graph's "
            f"only real copy. First: event_id={bad[0].get('event_id')!r}. NOTHING "
            "was written")


def _payload_unparseable(row: dict[str, Any]) -> bool:
    try:
        json.loads(row.get("payload"))
    except (TypeError, ValueError):
        return True
    return False


def _refuse_non_integral_seqs(missing: list[dict[str, Any]]) -> None:
    """REFUSE the whole backfill if any row's `seq` is not an integer (#15857 F5).

    ⛔ THE WRITER FLOORS (`int(seq)` in `event_record._write_event`), so copying a
    fractional `seq` — a MEASURED shape in this store — would write the record row
    at a coordinate the graph does not have. That is PERMANENT: the record is
    append-only and its INSERT is `ON CONFLICT DO NOTHING`, so re-running with the
    right value is a silent no-op. It also makes the tenant permanently
    un-`covered` (a fractional `seq` is an `unorderable` coordinate to
    `compare()`), hence un-strippable — so the run refuses BEFORE the first write,
    rather than skipping the bad row and leaving a half-backfilled tenant.
    """
    bad: list[str] = []
    for row in missing:
        try:
            event_store.assert_integral_seq(row.get("seq"), what="backfill")
        except ValueError as exc:
            bad.append(f"event_id={row.get('event_id')!r}: {exc}")
    if bad:
        raise CutoverRefused(
            f"{len(bad)} row(s) carry a `seq` this tool will not copy into the "
            "record — the writer would FLOOR it and the row would sit at a "
            "coordinate the graph does not have, permanently. NOTHING was "
            "written. First: " + bad[0])


def backfill(args) -> int:
    _, graph_rows = _open(args)
    verdict, held = _census_stream(args, graph_rows)
    missing = _missing_rows(graph_rows, held)
    print(f"graph rows: {len(graph_rows)}  record rows: {verdict['record_rows']}  "
          f"missing from the record: {len(missing)}  verdict: {verdict['verdict']}")
    for row in missing[:20]:
        print(f"  would write seq={row['seq']!r} type={row['type']!r} "
              f"event_id={row['event_id']!r}")
    if len(missing) > 20:
        print(f"  … and {len(missing) - 20} more")
    if not args.execute:
        print("\nPREVIEW — nothing was written. Pass --execute to write these rows.")
        # ⛔ 0 IS THE PREVIEW'S ANSWER, NOT THE CENSUS'S: the exit table ties `1` to
        # the census taken AFTER the writes landed, and a preview has no such
        # census. It printed the verdict above; a caller wiring `verify || backfill`
        # must not read this as "the backfill failed" (#15857 review, note).
        return 0

    # ⛔ EVERY PRECONDITION RUNS BEFORE THE FIRST WRITE (#15857 review, F5).
    _refuse_non_integral_seqs(missing)
    _refuse_unparseable_payloads(missing)

    inserted = 0
    duplicates = 0
    refused: dict[str, int] = {}
    for row in missing:
        # ⛔ THE WRITE GOES TO THE DSN THIS TOOL NAMED (`#15857` review, P1).
        # `dsn=` skips `event_record`'s `record_dsn()` lookup, so the row lands in
        # the store the census above READ — not in whatever `TORTOISE_RECORD_DSN`
        # happens to name in this shell. Without it, `--record-dsn` named the census
        # target and the ENVIRONMENT named the write's: measured, the inserts landed
        # in a different database (or were refused `unarmed` when the env was unset)
        # while the operator believed both halves addressed one store.
        outcome = event_record.write_event(
            row["seq"], row["type"], row["event_id"], _payload_of(row),
            ts=str(row.get("ts") or ""), tenant=(args.org_id, args.graph_id),
            graph=args.graph, dsn=args.record_dsn)
        if outcome.mirrored:
            inserted += 1
        elif outcome.status == event_record.DUPLICATE:
            duplicates += 1
        else:
            stage = str(outcome.refusal or outcome.status)
            refused[stage] = refused.get(stage, 0) + 1
    # The cache is process-local, so this only spares THIS process a re-census.
    # A running worker re-measures on its own: a REFUSED verdict within
    # `COVERAGE_TTL_SECONDS`, a verified one within `COVERAGE_VERIFIED_TTL_SECONDS`.
    event_record.reset_coverage_cache(args.graph)
    print(f"\ninserted {inserted}, already present {duplicates}, "
          f"refused {sum(refused.values())} {refused or ''}")
    if refused:
        print("the record REFUSED some rows — the census below will still report "
              "them missing (this is a real refusal, not a skip)", file=sys.stderr)
    _, graph_rows = _open(args)
    after, _ = _census_stream(args, graph_rows)
    print(f"verdict after backfill: {after['verdict']}")
    if not graph_rows:
        # `compare()` answers `no_verdict` over an empty graph. There is nothing to
        # backfill and nothing to cover — the same arm `verify` reports as 0.
        return 0
    # ⛔ ONE PREDICATE WITH THE OTHER TWO VERBS (`event_record.record_covers`,
    # `#15857` review): this test used to demand `verdict == covered`, so a tenant
    # whose graph had ever PURGED — the ordinary state of an established one, and
    # precisely the population a backfill is usually run for — was reported as a
    # FAILURE after the backfill had succeeded, while `verify` and `strip` on the
    # same tenant accepted it.
    if not event_record.record_covers(after):
        _report(after)
        return 1
    return 0


# ── strip ──────────────────────────────────────────────────────────────────

def _strip_digest(nodes: list[str], *, graph: str, org_id: str,
                  graph_id: str) -> str:
    """The plan's TOKEN: sha256 over the exact node set AND the target triple.

    ⛔ The tenant is IN the digest. A digest over the node set alone would let a
    plan made for one tenant be executed against another that happens to share
    the same `seq`/`event_id` shape — and `event_id` is a ULID, so "happens to
    share" is a collision an attacker picks, not one the store produces.
    """
    body = json.dumps({"nodes": sorted(nodes), "graph": graph, "org_id": org_id,
                       "graph_id": graph_id}, separators=(",", ":"),
                      ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _identity(row: dict[str, Any]) -> str:
    return f"{row['seq']}:{row['event_id']}"


def _write_plan(path: str, *, nodes: list[str], graph: str, org_id: str,
                graph_id: str, mode: str) -> str:
    digest = _strip_digest(nodes, graph=graph, org_id=org_id, graph_id=graph_id)
    plan = {
        "tool": PLAN_TOOL,
        "verb": "strip",
        "graph": graph,
        "org_id": org_id,
        "graph_id": graph_id,
        "mode": mode,
        "nodes": sorted(nodes),
        "digest": digest,
    }
    Path(path).write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    return digest


def _load_plan(path: str, confirm_digest: str) -> dict[str, Any]:
    try:
        plan = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:
        raise CutoverRefused(
            f"the plan at {path} could not be read ({type(exc).__name__}: {exc}) "
            "— nothing was written") from exc
    if not isinstance(plan, dict) or plan.get("tool") != PLAN_TOOL:
        raise CutoverRefused(
            f"the file at {path} is not a plan written by {PLAN_TOOL} — nothing "
            "was written")
    if plan.get("digest") != confirm_digest:
        raise CutoverRefused(
            f"the plan's OWN recorded digest ({plan.get('digest')!r}) disagrees "
            f"with --confirm-plan-digest ({confirm_digest!r}) — the file was "
            "edited after it was printed, so nothing was written")
    # ⛔ THE PLAN IS RE-DIGESTED FROM ITS OWN CONTENTS. Checking the recorded
    # `digest` field against the token only proves those two agree — an edit to
    # `nodes` leaves both halves untouched, so the recorded digest then describes
    # a population the file no longer names. Recomputing makes the plan
    # self-verifying: the token IS the node set.
    recomputed = _strip_digest(plan.get("nodes") or [],
                               graph=str(plan.get("graph") or ""),
                               org_id=str(plan.get("org_id") or ""),
                               graph_id=str(plan.get("graph_id") or ""))
    if recomputed != plan["digest"]:
        raise CutoverRefused(
            f"the plan's contents hash to {recomputed}, not its recorded digest "
            f"{plan['digest']} — the node set, the graph or the tenant was "
            "edited after the plan was printed. Nothing was written")
    return plan


def strip(args) -> int:
    mode = event_record.event_store_mode()
    if not args.execute:
        if not args.plan:
            raise CutoverRefused(
                "`strip --plan` needs a path: the plan IS the reviewed artefact, "
                "and there is no default location for one")
        db, graph_rows = _open(args)
        nodes = [_identity(row) for row in graph_rows]
        digest = _write_plan(args.plan, nodes=nodes, graph=args.graph,
                             org_id=args.org_id, graph_id=args.graph_id, mode=mode)
        verdict, _ = _census_stream(args, graph_rows)
        print(f"wrote plan {args.plan} — {len(nodes)} `:GraphEvent` node(s), "
              f"digest {digest}")
        print(f"live census: {verdict['verdict']} "
              f"(graph {verdict['graph_rows']}, record {verdict['record_rows']})")
        print("\nReview it, then run:\n  strip --execute --plan "
              f"{args.plan} --confirm-plan-digest {digest}")
        return 0

    # ── --execute: every precondition, each its own refusal, zero writes ──
    if not args.plan:
        raise CutoverRefused(
            "--execute needs --plan: the authority to delete an exact set of rows "
            "is a reviewed artefact, not a live census race. Nothing was written")
    if not args.confirm_plan_digest:
        raise CutoverRefused(
            "--execute needs --confirm-plan-digest: a plan FILE is not an "
            "approval. Nothing was written")
    plan = _load_plan(args.plan, args.confirm_plan_digest)
    if (plan.get("graph"), plan.get("org_id"), plan.get("graph_id")) != (
            args.graph, args.org_id, args.graph_id):
        raise CutoverRefused(
            f"the plan targets ({plan.get('graph')!r}, {plan.get('org_id')!r}, "
            f"{plan.get('graph_id')!r}) but this invocation names "
            f"({args.graph!r}, {args.org_id!r}, {args.graph_id!r}) — nothing was "
            "written")
    if mode != event_record.MODE_RECORD_ONLY:
        raise CutoverRefused(
            f"the strip requires {event_record.MODE_ENV}="
            f"{event_record.MODE_RECORD_ONLY!r} (this box is on {mode!r}). On any "
            "other rung the graph is a WRITE home, so a strip would delete rows "
            "the writer keeps re-creating and the readers still consult — and on "
            "`graph`/`mirror` it would delete the only copy. Nothing was written")

    db, graph_rows = _open(args)
    verdict, _ = _census_stream(args, graph_rows)
    if not event_record.record_covers(verdict):
        # ⛔ FALSIFIER (a): the SAME-PROCESS census, taken NOW. A short, permuted,
        # re-typed or no-verdict tenant is refused here, before the first delete —
        # with the SAME predicate the runtime gate uses, so a tenant whose graph has
        # only ever PURGED (the retention reading) is strippable, because every row
        # about to be deleted is provably in the record.
        _report(verdict)
        raise CutoverRefused(
            f"the record does not PROVE coverage right now (verdict "
            f"{verdict['verdict']!r}; {verdict['missing_event_ids']} graph "
            f"event_id(s) absent from the record, {verdict['reordered_event_ids']} "
            "at a different seq, "
            f"{int(verdict.get('type_mismatched') or 0)} event_id(s) carrying a "
            "DIFFERENT type in the two populations) — stripping would delete "
            "graph rows the record cannot reproduce. Nothing was written")
    live_digest = _strip_digest([_identity(row) for row in graph_rows],
                                graph=args.graph, org_id=args.org_id,
                                graph_id=args.graph_id)
    if live_digest != plan["digest"]:
        raise CutoverRefused(
            f"the live population no longer matches the plan (live {live_digest}, "
            f"plan {plan['digest']}) — re-take the plan. Nothing was written")

    # ⛔ DELETED BY THE PLAN'S OWN IDENTITY SET, never by label (#15857 review, F6).
    # `MATCH (e:GraphEvent) WITH e LIMIT $batch DETACH DELETE e` deletes whatever
    # the label holds WHEN THE LOOP RUNS, so a row written between the digest
    # comparison and the first batch — from any process still on `graph`/`mirror`
    # for this graph — would be deleted although it is in NO plan and, if its record
    # row has not landed, in no record either: the graph's only copy. It also makes
    # the loop unbounded under a concurrent writer (it ended on "removed 0").
    # Naming the ids binds the delete to the reviewed artefact and bounds the work
    # to `len(plan['nodes'])`.
    ids = [node.split(":", 1)[1] for node in plan["nodes"]]
    g = db.select_graph(args.graph)
    # ⛔ THE DELETE LIVES IN `event_store` (#15857): one `.query(` site for a
    # `:GraphEvent` delete in the whole tree, because the privatisation ratchet
    # reds on an ADDED untyped receiver and a FalkorDB handle cannot be typed.
    # `delete_graph_events` also enforces the two properties below in ONE place
    # rather than in each caller.
    deleted = event_store.delete_graph_events(g, ids, batch=DELETE_BATCH)
    # ⛔ `:GraphEventMeta` IS NEVER TOUCHED, and this is the assertion rather than
    # a promise: the strip's statement names `(:GraphEvent)` only, so the
    # allocator's node is out of its reach by construction. It is printed because
    # the operator's next question is always "did it delete the watermark too".
    print(f"stripped {deleted} `:GraphEvent` node(s) from {args.graph!r}; "
          "`:GraphEventMeta` untouched (last_seq/first_seq preserved, #12894)")
    short = len(ids) - deleted
    if short:
        # Rows the plan named that were already gone: informational, never a
        # failure — a peer on `record_only` may have purged them.
        print(f"  {short} planned row(s) were already absent (re-measure with `verify`)")
    return 0


# ── verify ─────────────────────────────────────────────────────────────────

def verify(args) -> int:
    _, graph_rows = _open(args)
    verdict, _ = _census_stream(args, graph_rows)
    verdict["graph"] = args.graph
    verdict["org_id"] = args.org_id
    verdict["graph_id"] = args.graph_id
    _report(verdict)
    if not graph_rows:
        # `compare()` answers `no_verdict` over an empty graph, which is right for
        # the GATE (an empty graph is the purged/mistyped case) and wrong for the
        # OPERATOR: after a strip the graph is empty BY DESIGN and there is
        # nothing to cover. `verify` says so.
        print("the graph holds no `:GraphEvent` rows — there is nothing to cover.",
              file=sys.stderr)
        return 0
    # ⛔ ONE PREDICATE WITH THE RUNTIME GATE (`event_record.record_covers`, #15857
    # review P2). This verb used to exit 1 on every `short`, including the RETENTION
    # reading the gate ACCEPTS — so a tenant whose graph had ever purged (the
    # ordinary state of an established one: `purge_expired`/`purge_overflow` are
    # default-armed) could be served by the feed and never verified here, and the
    # strip below then refused it as a copy loss it had just counted as ZERO.
    if event_record.record_covers(verdict):
        return 0
    # ⛔ A PRODUCED NEGATIVE IS EXIT 1, NOT EXIT 2 (`#15857` review). The type-swap
    # arm is the one that used to fall through: `compare()` answers `covered` on a
    # same-size population whose rows carry each other's `type`s, the predicate
    # correctly refuses it — and this verb then printed "NO VERDICT was produced",
    # which is false (a verdict WAS produced, and stdout carries it) and told an
    # operator or a `verify || backfill` wire to treat a real disagreement as an
    # infrastructure retry. Exit 2 stays for the shapes where `compare()` itself
    # produced nothing.
    if verdict["verdict"] in (event_record.COVERED, event_record.SHORT):
        return 1
    print("NO VERDICT was produced — a store could not be read, or a population "
          "was empty/mistyped.", file=sys.stderr)
    return 2


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--graph-uri", default=os.environ.get("TORTOISE_DB_URI"))
    # ⛔ REQUIRED, with no default: a read against an absent graph CREATES it.
    parser.add_argument("--graph", required=True)
    parser.add_argument("--record-dsn",
                        default=os.environ.get("TORTOISE_RECORD_DSN"))
    parser.add_argument("--org-id", required=True)
    parser.add_argument("--graph-id", required=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="verb", required=True)

    p_verify = sub.add_parser(
        "verify", help="does the record provably cover the graph? (read-only)")
    _add_common(p_verify)

    p_back = sub.add_parser(
        "backfill", help="write the rows the record lacks (preview by default)")
    _add_common(p_back)
    p_back.add_argument("--execute", action="store_true",
                        help="actually write (absent = preview)")

    p_strip = sub.add_parser(
        "strip", help="delete :GraphEvent nodes (digest-bound; --plan then --execute)")
    _add_common(p_strip)
    p_strip.add_argument("--plan", help="plan file to write (or to execute)")
    p_strip.add_argument("--execute", action="store_true",
                         help="actually delete (absent = write the plan)")
    p_strip.add_argument("--confirm-plan-digest",
                         help="the sha256 token the plan printed")

    args = parser.parse_args(argv)

    if not args.graph_uri:
        print("no graph URI: pass --graph-uri or set TORTOISE_DB_URI. "
              "NO VERDICT was produced.", file=sys.stderr)
        return 2
    if not args.record_dsn:
        print("no record DSN: pass --record-dsn or set TORTOISE_RECORD_DSN. "
              "NO VERDICT was produced.", file=sys.stderr)
        return 2

    verb = {"verify": verify, "backfill": backfill, "strip": strip}[args.verb]
    try:
        return verb(args)
    except CutoverRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # a store that refused is not a verdict (#9551)
        print(f"a store could not be read ({type(exc).__name__}: {exc}). "
              "NO VERDICT was produced.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
