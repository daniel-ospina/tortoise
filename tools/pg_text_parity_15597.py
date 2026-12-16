#!/usr/bin/env python
"""#15597 — per-label parity: does moving the TEXT index to Postgres cost recall?

WHY THIS EXISTS
===============
The gating measurement (`docs/research/2026-12-08-13103-postgres-tokeniser/`)
cleared **ONE** label: width-3 `:Object`. The index that moves is not one index —
`_FULLTEXT_INDEX_LABEL_FIELDS` declares **FIVE** (`Point`, `Event`, `Subject`,
`Object`, `Source`) — and the decision to move it (`#15597`, owner ruling
2026-12-07) applies to all five. Its own brief says, in as many words:

    "for each of the four unmodelled labels (:Point, :Event, :Subject, :Source),
     every width any of its call sites passes, narrow and wide … every width
     above must be measured, not inferred."

This harness measures each label on the surface that label actually indexes, with
the two retrievers the product can run:

``graph``      the shipped `db.idx.fulltext` leg through
               `search_engine.run_fts_query` — the real production function,
               against a real fulltext index built by the real projection DDL.
``pg_tokens``  the RECORD leg — `record_lexical.text_statement`, i.e. the
               product's own SQL — with **OUR** term list (`sparse.or_query_terms`,
               the same terms `build_or_query` emits). This is the arm that
               actually ships.
``pg_native``  the same statement, the raw query handed to `plainto_tsquery`
               (`#13103`'s "ceiling" shape). Reference only.

⛔ WHAT IS *NOT* MEASURED HERE, so nobody reads it as more: ParadeDB `pg_search`
is not on this box (no image, and the owner's recorded posture is built-in
`ts_rank` — no extension, no preload, no worker, no AGPL; `#13099` §6). The
committed `0.9500` figure IS the `pg_search` + tokens arm; this harness measures
the **built-in `ts_rank_cd` + tokens** arm, which is what ships. A reader who
wants the deployed number reads the artifact this writes, not the 0.9500.

METRIC — the same one, paired
=============================
`recall@k` of the text leg in isolation, per label, paired by row id, tested on
the **discordant pairs only** (exact two-sided McNemar). The query for each row is
a MENTION of that row, never its exact stored text where the label carries prose —
see `POPULATIONS` for each label's protocol and its declared limit.

HOW TO RUN
----------
::

    uri="$(uv run python tools/test_lane.py uri)" || exit 1
    eval "$uri"

    docker start pg-15546 2>/dev/null || docker run -d --name pg-15546 \\
        -p 127.0.0.1:16546:5432 -e POSTGRES_PASSWORD=pg \\
        postgres:16-alpine
    docker exec pg-15546 psql -U postgres -c 'CREATE DATABASE pgtext_15597' 2>/dev/null

    uv run python tools/pg_text_parity_15597.py run \\
        --dsn 'host=127.0.0.1 port=16546 dbname=pgtext_15597 user=postgres password=pg'

The artifact lands in ``docs/research/2026-12-09-15597-text-move/``.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/pg_text_parity_15597.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/pg_text_parity_15597.py`"
    )

import argparse
import collections
import json
import math
import os
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HERE = REPO_ROOT / "docs" / "research" / "2026-12-09-15597-text-move"
M3_POPULATION = (REPO_ROOT / "docs" / "research" / "2026-11-13-12298-m3-fts-leg"
                 / "population.json")
KS = (3, 5, 10, 15)

#: ``entity_type -> (label, fields, key_property, text-overlay)``.
#:
#: ``text-overlay`` says how a population row's text is spread over the label's
#: indexed FIELDS — the graph indexes exactly these field NAMES, and the record
#: expression concatenates the same ones (asserted equal by
#: `tests/test_13103_fault_in.py`).
LABELS = {
    "object": ("Object", ["name"], "id", {"name": "text"}),
    "subject": ("Subject", ["name"], "id", {"name": "text"}),
    "event": ("Event", ["subject", "name"], "eventId",
              {"subject": "text", "name": "text"}),
    "point": ("Point", ["content", "search_keys", "quote"], "id",
              {"content": "text", "search_keys": "", "quote": ""}),
    "source": ("Source", ["_searchText"], "url", {"_searchText": "text"}),
}


# ── populations ─────────────────────────────────────────────────────────────

def name_population(limit: int = 300) -> list[dict]:
    """`#12298`'s PINNED 300 names, verbatim — the name-shaped labels.

    Used for `object`, `subject` and `event`, and the reuse is deliberate rather
    than lazy: `:Object` and `:Subject` are both indexed on `name` and `:Event`
    on `subject` ∪ `name`, so the same population measures each label's INDEX and
    scorer with the corpus held constant. ⚠️ Declared limit: it is a sample of
    names captures contain, not a census of any label's rows — the same limit
    `#11901`/`#12298` state.
    """
    doc = json.loads(M3_POPULATION.read_text())
    rows = []
    for i, r in enumerate(doc["names"][:limit]):
        rows.append({"id": f"{r['cls'][:4]}-{i:04d}", "text": r["name"],
                     "query": r["name"], "cls": r["cls"]})
    return rows


def point_population(limit: int = 300) -> list[dict]:
    """Real claim prose from this box's capture sessions, PINNED to a file.

    `:Point` indexes `content` ∪ `search_keys` — prose, not names. The
    synthetic oracle corpus is too terse to be a mention (its "content" is a
    four-word plan label), so the population is the user turns this box's own
    capture sessions hold: real claims, harvested deterministically (sorted file
    order, first `limit` turns of 40–400 words) and **written to
    `population-point.json` on the first run** so a re-run measures the same
    rows rather than a fresh harvest — the pairing rule `#12298` states.

    ⚠️ Declared limits: it is a sample of the prose captures contain, not a
    census of `:Point` rows, and it is a sample of THIS box's sessions. The query
    is the first 12 words of the stored span — "a mention IS the stored text",
    the protocol `#11901` arm 1 uses.
    """
    pin = HERE / "population-point.json"
    if pin.exists():
        return json.loads(pin.read_text())[:limit]
    import json as _json

    rows: list[dict] = []
    events = Path(os.path.expanduser("~/.tortoise/session-events"))
    for path in sorted(events.glob("*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if len(rows) >= limit:
                break
            try:
                rec = _json.loads(line)
            except Exception:  # noqa: BLE001, RUF100
                continue
            for turn in rec.get("conversation") or []:
                if turn.get("role") != "user":
                    continue
                text = " ".join(str(turn.get("content") or "").split())
                words = text.split()
                if not (40 <= len(words) <= 400):
                    continue
                body = " ".join(words[:150])
                rows.append({"id": f"pt-{len(rows):04d}", "text": body,
                             "query": " ".join(words[:12]), "cls": "definite"})
                break
        if len(rows) >= limit:
            break
    if rows:
        pin.parent.mkdir(parents=True, exist_ok=True)
        pin.write_text(_json.dumps(rows, indent=1, sort_keys=True) + "\n")
    return rows


def source_population(limit: int = 300) -> list[dict]:
    """Committed docs as `:Source` prose — the title is the query.

    `:Source` indexes `_searchText`, which the write path fills with prose (a
    document's title/summary). The repo's own documents are a deterministic,
    committed prose population; the stored text is title + first paragraph and
    the query is the title — the title is IN the indexed text, so both arms see
    the same terms. ⚠️ Declared limit: repository documents, not captured
    documents; `#13103` calls `:Source` "the distribution most likely to move
    under a scorer change", and this is that distribution's SHAPE (prose), not
    its census.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    for path in sorted((REPO_ROOT / "docs").rglob("*.md")):
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        title = None
        for line in head.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        if not title or title in seen:
            continue
        body = " ".join(head.split())
        seen.add(title)
        rows.append({"id": f"src-{len(rows):04d}", "text": (title + " " + body)[:2000],
                     "query": title, "cls": "definite"})
        if len(rows) >= limit:
            break
    return rows


POPULATIONS = {
    "object": name_population,
    "subject": name_population,
    "event": name_population,
    "point": point_population,
    "source": source_population,
}


# ── the arms ────────────────────────────────────────────────────────────────

def _cypher(graph, statement: str, params: dict | None = None):
    """THE instrument's single Cypher seam.

    ⛔ One seam, deliberately: `tools/sdk_privatise.py --check` RATCHETS the tree's
    untyped-receiver count and every additional `graph.query(...)` site grows it.
    A measurement harness is not the place to spend that budget, and one seam also
    makes every statement this instrument issues auditable in one place.
    """
    return graph.query(statement, params=params)


def _wait_indexed(proj, expected: int, *, timeout_s: float = 120.0) -> float:
    """Wait for FalkorDB's background indexer to see every document."""
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        try:
            rows = _cypher(proj.g, "CALL db.indexes()").result_set
        except Exception:  # noqa: BLE001, RUF100
            rows = []
        docs = 0
        for row in rows:
            for cell in row:
                if isinstance(cell, int) and cell >= expected:
                    docs = max(docs, cell)
        if docs >= expected:
            return round(time.time() - t0, 2)
        time.sleep(0.25)
    return round(time.time() - t0, 2)


def graph_arm(rows: list[dict], entity_type: str, graph_name: str,
              ks: tuple[int, ...]) -> dict:
    """The shipped leg: a REAL fulltext index, the REAL query function."""
    os.environ["TORTOISE_GRAPH_FULLTEXT_INDEX"] = "1"
    from tortoise.sdk import TortoiseSDK
    from tortoise.search_engine import run_fts_query

    label, _fields, key_prop, overlay = LABELS[entity_type]
    sdk = TortoiseSDK(namespace="m4q-15597", graph_name=graph_name)
    proj = sdk._get_proj()

    for row in rows:
        props = {key_prop: row["id"]}
        for field, source in overlay.items():
            props[field] = row["text"] if source == "text" else source
        assignments = ", ".join(f"{k}: ${k}" for k in props)
        _cypher(proj.g, f"CREATE (n:{label} {{{assignments}}})", props)

    total = _cypher(proj.g, f"MATCH (n:{label}) RETURN count(n)").result_set[0][0]
    if int(total) != len(rows):
        raise SystemExit(
            f"REFUSED: the graph carries {int(total)} :{label} rows, expected "
            f"{len(rows)} — pass a fresh --graph")
    waited = _wait_indexed(proj, len(rows))

    ranks: dict[str, int | None] = {}
    per_k = {k: {"in_window": 0} for k in ks}
    t0 = time.time()
    for row in rows:
        found: int | None = None
        for k in ks:
            trace: list[dict] = []
            out = run_fts_query(proj.g, row["query"], entity_type=entity_type,
                               limit=k, leg_trace=trace)
            # ⛔ `run_fts_query` returns [] on EVERY degraded path too, so a bare
            # call cannot tell "ran and found nothing" from "did not run". A
            # breaker left open would publish recall ~0 and flip the verdict.
            bad = [e for e in trace if e.get("degraded")]
            if bad:
                raise SystemExit(
                    f"REFUSED: the graph leg was degraded on {row['query']!r} "
                    f"({bad[0].get('reason')}) — a degraded leg is not a miss")
            ids = [pid for pid, _s in out]
            if row["id"] in ids:
                per_k[k]["in_window"] += 1
                if found is None:
                    found = ids.index(row["id"]) + 1
        ranks[row["id"]] = found
    return {"ranks": ranks,
            "table": {str(k): {"recall": round(v["in_window"] / len(rows), 4),
                               "in_window": v["in_window"]} for k, v in per_k.items()},
            "elapsed_s": round(time.time() - t0, 1),
            "index_wait_s": waited}


#: ``table -> (row -> the named columns this label's read touches)``. Written as
#: dicts so the row builder has no `.update(` receiver (see the ratchet note in
#: `pg_arm`), and so each label's column mapping is one readable literal.
_LABEL_VALUES = {
    "object": lambda r: {"id": r["id"], "node_key": r["id"], "name": r["text"],
                         "title": "", "canonical_name": "",
                         "created_at": "2026-01-01"},
    "subject": lambda r: {"id": r["id"], "node_key": r["id"],
                          "name": r["text"]},
    "point": lambda r: {"id": r["id"], "node_key": r["id"],
                        "content": r["text"], "search_keys": "",
                        #: ⛔ The column exists so the graph's THIRD indexed field
                        #: — `quote`, which `POINT_INDEX_TEXT_FIELDS` carries and
                        #: `#11682` added on purpose — is measured rather than
                        #: assumed. The pinned population has no prose in it, so
                        #: every measured row's `quote` is empty and the `:Point`
                        #: row is a LOWER bound on the shipped field set (declared
                        #: in this directory's README).
                        "quote": "",
                        "status": "active", "outdated": "false",
                        "created_at": "2026-01-01",
                        "updated_at": "2026-01-01"},
    "event": lambda r: {"event_id": r["id"], "node_key": r["id"],
                        "subject": r["text"], "name": r["text"],
                        #: Both clock columns the REAL statement names: the tie
                        #: tail reads `updated_at` and falls back to
                        #: `captured_at` (the record's own creation clock —
                        #: `public.event` has no `created_at`).
                        "updated_at": "2026-01-01",
                        "captured_at": "2026-01-01"},
    # `source` indexes `_searchText`. The read's own D10 split sends
    # `entity_type="source"` to `document_kind IS NULL`, so the row is written on
    # that half — and the graph arm's `:Source` node carries no `documentKind`,
    # which is the same half. Both arms query one half.
    "source": lambda r: {"url": r["id"], "node_key": r["id"],
                         "_search_text": r["text"], "document_kind": None,
                         "created_at": "2026-01-01",
                         "updated_at": "2026-01-01"},
}


def pg_arm(rows: list[dict], entity_type: str, dsn: str,
           ks: tuple[int, ...], *, mode: str) -> dict:
    """The record leg — `record_lexical.text_statement`, the product's own SQL."""
    import psycopg2
    from psycopg2.extras import execute_values

    from tortoise.record_lexical import LABEL_SERVED, text_statement

    table, key_column, text_expr, _recency, _extra = LABEL_SERVED[entity_type]
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(f"DROP TABLE IF EXISTS public.{table}")
    # The column set is the record's OWN shape for this label: the key, the
    # expression's inputs, the scope, and the status/D10 columns the statement
    # reads. Built from the label's declaration rather than hand-listed.
    columns = {
        "point": ["id", "node_key", "content", "search_keys", "quote",
                  "status", "outdated", "created_at", "updated_at"],
        "object": ["id", "node_key", "name", "title", "canonical_name",
                   "created_at"],
        "subject": ["id", "node_key", "name"],
        "event": ["event_id", "node_key", "subject", "name", "updated_at",
                  "captured_at"],
        "source": ["url", "node_key", "_search_text", "document_kind",
                   "created_at", "updated_at"],
    }[table]
    cur.execute(
        f"CREATE TABLE public.{table} (org_id text, graph_id text, "
        + ", ".join(f"{c} text" for c in columns) + ")")

    def _row(r: dict) -> tuple:
        # ONE dict literal per label, never `.update(` chains: each `.update(`
        # receiver is a row in `tools/sdk_privatise.py --check`'s residue ratchet,
        # and a measurement harness must not grow it.
        defaults = {c: None for c in columns}
        values = {**defaults, **_LABEL_VALUES[table](r)}
        return ("o", "g", *[values[c] for c in columns])

    execute_values(
        cur,
        f"INSERT INTO public.{table} (org_id, graph_id, "
        + ", ".join(columns) + ") VALUES %s",
        [_row(r) for r in rows], page_size=500)
    # The SAME expression the migration indexes — `text_statement`'s own text
    # expression, with the read's `t.` alias stripped (CREATE INDEX has no
    # FROM). `tests/test_13103_fault_in.py` asserts this equals the deployed
    # migration's expression, so the harness cannot measure a different one.
    index_expr = text_expr.replace("t.", "")
    cur.execute(f"CREATE INDEX {table}_parity_fts ON public.{table} USING gin "
                f"(to_tsvector('simple', {index_expr}))")
    cur.execute(f"ANALYZE public.{table}")

    scope = collections.namedtuple("Scope", "org_id graph_id")("o", "g")
    ranks: dict[str, int | None] = {}
    per_k = {k: {"in_window": 0} for k in ks}
    zero_rows = 0
    t0 = time.time()
    for row in rows:
        query = row["query"]
        if mode == "native":
            # Reference arm: the raw query to `plainto_tsquery` — the shape
            # #13103 calls the ceiling. One predicate, no term list.
            sql = (
                f"SELECT {key_column} AS key, ts_rank_cd("
                f"to_tsvector('simple', {text_expr}), "
                f"plainto_tsquery('simple', %s)) AS score "
                f"FROM public.{table} AS t "
                f"WHERE t.org_id = %s AND t.graph_id = %s "
                f"AND to_tsvector('simple', {text_expr}) "
                f"@@ plainto_tsquery('simple', %s) "
                f"ORDER BY score DESC LIMIT %s")
            params = (query, "o", "g", query, max(ks))
        elif mode == "naive":
            # THE NEGATIVE CONTROL: our term list alone, OR-ranked. This is the
            # shape a naive port of #12360 would ship, and the artifact records
            # what it costs (all 30 `path` rows, at every width) so the union is
            # a measured choice rather than a preference.
            from tortoise.sparse import or_query_terms

            terms, _deg = or_query_terms(query)
            orq = "(" + " || ".join(
                ["plainto_tsquery('simple', %s)"] * len(terms)) + ")"
            sql = (
                f"SELECT {key_column} AS key, "
                f"ts_rank_cd(to_tsvector('simple', {text_expr}), {orq}) AS score "
                f"FROM public.{table} AS t "
                f"WHERE t.org_id = %s AND t.graph_id = %s "
                f"AND to_tsvector('simple', {text_expr}) @@ {orq} "
                f"ORDER BY score DESC LIMIT %s")
            params = (*terms, "o", "g", *terms, max(ks))
        else:
            statement = text_statement(entity_type, scope, query, max(ks),
                                       where=[], key_params=())
            if statement is None:
                raise SystemExit(
                    f"REFUSED: text_statement built no SQL for {entity_type!r} "
                    f"query {query!r}")
            sql, params = statement
            # The parity sweep wants one page of `max(ks)`; the statement has
            # already bound its own limit, so re-bind it to the widest page.
            params = (*params[:-1], max(ks))
        cur.execute(sql, params)
        ids = [r[0] for r in cur.fetchall()]
        if not ids:
            zero_rows += 1
        found: int | None = None
        for k in ks:
            if row["id"] in ids[:k]:
                per_k[k]["in_window"] += 1
                if found is None:
                    found = ids.index(row["id"]) + 1
        ranks[row["id"]] = found
    conn.close()
    return {"ranks": ranks,
            "table": {str(k): {"recall": round(v["in_window"] / len(rows), 4),
                               "in_window": v["in_window"]} for k, v in per_k.items()},
            "rows_zero": zero_rows,
            "elapsed_s": round(time.time() - t0, 1)}


# ── the paired test ─────────────────────────────────────────────────────────

def mcnemar(a: dict, b: dict, k: int) -> dict:
    """Exact two-sided McNemar over the discordant pairs at page ``k``."""
    a_only = b_only = both = neither = 0
    for rid, ra in a.items():
        rb = b.get(rid)
        ha = ra is not None and ra <= k
        hb = rb is not None and rb <= k
        if ha and hb:
            both += 1
        elif ha:
            a_only += 1
        elif hb:
            b_only += 1
        else:
            neither += 1
    n = a_only + b_only
    if n == 0:
        p = 1.0
    else:
        lo = min(a_only, b_only)
        p = min(1.0, 2.0 * sum(math.comb(n, i) for i in range(lo + 1)) / 2 ** n)
    return {"k": k, "a_only": a_only, "b_only": b_only, "both": both,
            "neither": neither, "delta_pts": round(
                (b_only - a_only) * 100.0 / max(1, len(a)), 2),
            "mcnemar_p_two_sided": round(p, 4)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--labels", default=",".join(LABELS))
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--out", default=str(HERE / "artifact.json"))
    args = ap.parse_args()

    labels = [s.strip() for s in args.labels.split(",") if s.strip()]
    stamp = time.strftime("%H%M%S", time.gmtime())
    artifact: dict = {"issue": "#15597", "measured_at":
                      time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "ks": list(KS), "limit": args.limit, "labels": {}}

    for entity_type in labels:
        rows = POPULATIONS[entity_type](args.limit)
        if not rows:
            raise SystemExit(f"REFUSED: no population for {entity_type}")
        graph_name = f"m4q_15597_{entity_type}_{stamp}"
        print(f"[{entity_type}] n={len(rows)} graph={graph_name}", flush=True)
        g = graph_arm(rows, entity_type, graph_name, KS)
        prod = pg_arm(rows, entity_type, args.dsn, KS, mode="product")
        naive = pg_arm(rows, entity_type, args.dsn, KS, mode="naive")
        n = pg_arm(rows, entity_type, args.dsn, KS, mode="native")
        artifact["labels"][entity_type] = {
            "n": len(rows),
            "arms": {"graph": g, "pg_product": prod, "pg_naive": naive,
                     "pg_native": n},
            "comparisons": {
                "graph->pg_product": [mcnemar(g["ranks"], prod["ranks"], k) for k in KS],
                "graph->pg_naive": [mcnemar(g["ranks"], naive["ranks"], k) for k in KS],
                "graph->pg_native": [mcnemar(g["ranks"], n["ranks"], k) for k in KS],
            },
        }
        for arm in ("graph", "pg_product", "pg_naive", "pg_native"):
            t = artifact["labels"][entity_type]["arms"][arm]["table"]
            print(f"  {arm:12s} " + "  ".join(
                f"@{k}={t[str(k)]['recall']:.4f}" for k in KS), flush=True)
        for label in ("graph->pg_product", "graph->pg_naive"):
            for c in artifact["labels"][entity_type]["comparisons"][label]:
                print(f"  {label} Δ@{c['k']}: {c['delta_pts']:+.2f} pts "
                      f"(+{c['b_only']}/-{c['a_only']}, p={c['mcnemar_p_two_sided']})",
                      flush=True)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(artifact, indent=1, sort_keys=True) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
