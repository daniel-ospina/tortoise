#!/usr/bin/env python
"""#13103 — does Postgres text search hold the shipped recall when it is fed OUR
tokeniser? (the quality half of the M4 "drop the graph's fulltext index" trade-off)

WHY THIS EXISTS
---------------
M4 measured what a *kept* fulltext index costs during a bulk restore: the
bystander's worst ping goes **358.9 ms -> 1535.2 ms** (20k -> 90k nodes) with the
index kept, against **10.6 ms -> 41.2 ms** with it dropped
(``docs/evidence/12766-fulltext-restore/``). So there is a real reason to move
text search off the graph. Whether that is *acceptable* is a quality question,
and this file is the measurement that answers it.

THE TRAP THIS AVOIDS
--------------------
M3 (``docs/research/2026-11-13-12298-m3-fts-leg/``) published a table that reads
like "Postgres costs 25 points":

    falkordb_tfidf            0.7133
    postgres_bm25/tokens      0.7267
    postgres_bm25/native      0.9633
    falkordb__tokens_fixed    0.9633

Read as "the stores differ", that is wrong in BOTH directions, and the second
half of the story is the one this lane measures. The ``tokens`` arms on either
store were handed a term list that had already **split ``web_search`` into
``web`` + ``search``** — and *both* indexes store that name as ONE token
(RediSearch treats ``_`` as a word character, and pg_search 0.26.6's ``USING
bm25`` default tokeniser does the same: measured in this directory's
``README.md`` §2, not assumed). So ``postgres_bm25/tokens`` was not measuring
BM25 against TF-IDF; it was measuring **a query that addresses terms the index
never holds**, on either store.

``falkordb__tokens_fixed`` recovered the 25 points by appending the
``_``-preserving runs as OR alternatives (#12360, since landed default-ON). The
question this lane exists to answer is the one nobody measured: **hand Postgres
the SAME repaired term list, and does it hold ~0.96?**

WHAT IS MEASURED
----------------
The corpus, the queries and the relevance judgements are **M3's, untouched**:
the pinned ``population.json`` (300 names, digest-checked) is read by every arm
in one process, with the same ids. The metric is the same ``recall@k``, the same
primary ``k=3``, and the same paired test (exact two-sided McNemar, discordant
pairs only).

The arms are M3's OWN functions — ``arm_falkordb`` and ``arm_postgres`` imported
from ``tools/m3_fts_leg_recall.py`` — run twice each with
``TORTOISE_UNDERSCORE_TERMS`` off and on. Nothing is re-implemented, so a
difference between this run and the committed artifact is a difference in the
WORLD (the #12360 tail landing, the box), not in the instrument. That is what
makes "the baseline was reproduced" a claim with evidence behind it.

    falkordb/tokens_off   the shipped leg with the composite tail DISABLED
                          -> reproduces the committed 0.7133
    falkordb/tokens_on    the shipped leg as it ships TODAY (tail default-ON)
                          -> reproduces the committed 0.9633
    pg/tokens_off         Postgres, our term list, tail OFF -> the committed 0.7267
    pg/tokens_on          Postgres, our term list, tail ON  -> THE QUESTION
    pg/native             Postgres, its own analyser on the sanitised query
                          (measured in BOTH passes; identical rank maps are the
                          self-check that the switch cannot touch this arm)

⛔ ``pg/native`` is NOT the shipping candidate — it hands the store a raw string
the product does not build. It is the ceiling, and the gap between it and
``pg/tokens_on`` is what our tokeniser still costs.

⛔ Nothing here runs against a production graph. The FalkorDB target is the
worktree's OWN private lane container (``tools/test_lane.py``); Postgres is a
local throwaway ``paradedb/paradedb:0.26.6-pg16`` on 127.0.0.1.

HOW TO RUN
----------
::

    uri="$(uv run python tools/test_lane.py uri)" || exit 1
    eval "$uri"

    docker run -d --name m3-paradedb -p 127.0.0.1:16550:5432 \\
        -e POSTGRES_PASSWORD=pg -e POSTGRES_DB=m3 \\
        paradedb/paradedb:0.26.6-pg16
    docker exec m3-paradedb psql -U postgres -d m3 \\
        -c 'CREATE EXTENSION IF NOT EXISTS pg_search'

    uv run python docs/research/2026-12-08-13103-postgres-tokeniser/probe.py \\
        run --pg-dsn 'host=127.0.0.1 port=16550 dbname=m3 user=postgres password=pg'

⛔ ``uv sync --all-extras`` FIRST: ``arm_postgres`` does a bare ``import
psycopg2``, which is the ``postgres`` extra (``pyproject.toml``) and is NOT in
the default env — the recipe above raises ``ModuleNotFoundError`` without it.
Do NOT write ``uv sync --extra postgres``: an explicit ``--extra`` is EXACT and
silently removes ``embeddings``/``parity`` (``AGENTS.md``).

Writes ``artifact.json`` beside this file and prints the table.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"probe.py requires Python >= 3.12 (got {sys.version_info[0]}."
        f"{sys.version_info[1]}) — run it as `uv run python …`"
    )

import argparse
import json
import os
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HERE = Path(__file__).resolve().parent
M3_DIR = REPO_ROOT / "docs" / "research" / "2026-11-13-12298-m3-fts-leg"

#: The switch that turns #12360's `_`-preserving composite tail on and off. It
#: is the product's own bisect switch (``tortoise/sparse.py``), read at CALL time
#: by ``env_flag`` — which is why flipping ``os.environ`` between arms inside one
#: process is sound rather than a shortcut.
UNDERSCORE_ENV = "TORTOISE_UNDERSCORE_TERMS"

KS = (3, 5, 10, 15)


def _m3():
    """The M3 instrument, imported — never re-implemented."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "m3_fts_leg_recall", REPO_ROOT / "tools" / "m3_fts_leg_recall.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _set_switch(on: bool) -> None:
    os.environ[UNDERSCORE_ENV] = "1" if on else "0"
    # Prove the product agrees with what we just asked for. A silent no-op here
    # would make every arm below measure the SAME configuration and still print
    # two different-looking rows.
    from tortoise.sparse import underscore_terms_enabled
    if underscore_terms_enabled() is not on:
        raise SystemExit(
            f"REFUSED: {UNDERSCORE_ENV}={os.environ[UNDERSCORE_ENV]!r} did not "
            f"move `underscore_terms_enabled()` — the switch is not live in "
            f"this process, so every arm would measure one configuration.")


def _control_identity(rows: list[dict], m3) -> dict:
    """Byte-identity of the term list vs ``build_or_query``, WITHOUT the
    recovery-independence refusal `assert_terms_match` also carries.

    The refusal is right for a run that wants a distinct recovery arm; it is
    wrong for this lane, whose whole point is that the shipped arm now IS the
    repaired one. What must still hold — and is asserted here — is that the
    terms this lane hands Postgres are exactly the terms the product emits.
    """
    from tortoise.sparse import build_or_query, escape_redisearch_literal

    bad: list[tuple[str, str, str]] = []
    degenerate_n = 0
    collapsed_n = 0
    for row in rows:
        q = m3._sanitise(row["name"])
        terms, degenerate = m3.production_terms(q)
        degenerate_n += int(degenerate)
        rebuilt = build_or_query(q)
        expected = (escape_redisearch_literal(q) if degenerate
                    else "|".join(terms))
        if rebuilt != expected:
            bad.append((q, expected, rebuilt))
        collapsed_n += int(m3.recovery_query(q) == rebuilt)
    if bad:
        raise SystemExit(
            "REFUSED: the controlled token set does not reproduce "
            f"build_or_query for {len(bad)} of {len(rows)} queries "
            f"(first: {bad[0]!r}) — a tokenizer control that has drifted "
            "measures the wrong thing.")
    return {"queries": len(rows), "degenerate": degenerate_n,
            "tokens_controlled": len(rows) - degenerate_n,
            "recovery_independent": len(rows) - collapsed_n,
            "note": ("recovery_independent == 0 here is the EXPECTED collapse: "
                     "with the #12360 tail default-ON the composite terms "
                     "`recovery_query` would add are already emitted by "
                     "`build_or_query`, i.e. M3's recovery arm has become the "
                     "shipped path. The OFF state above is the distinct one.")}


def run(args: argparse.Namespace) -> int:
    m3 = _m3()
    pop_file = Path(args.population_file)
    if not pop_file.exists():
        raise SystemExit(
            f"REFUSED: no pinned population at {pop_file} — this lane reuses "
            f"M3's set rather than building one (#13103).")
    pop = json.loads(pop_file.read_text())
    rows = pop["names"]
    ks = KS
    print(f"population: {len(rows)} names (digest {pop['digest']}) "
          f"from {pop_file}", flush=True)

    # The token-set control, re-verified in THIS process. A "controlled" arm
    # that drifted from `build_or_query` would measure a tokeniser that is not
    # the product's and look perfectly healthy.
    #
    # ⛔ Only the OFF state can go through M3's `assert_terms_match`: it also
    # refuses when the recovery arm has collapsed into the shipped one, and with
    # the tail default-ON that collapse is TOTAL and CORRECT — the composites
    # `recovery_query` would add are already in `build_or_query`'s output. Its
    # own message says what to do ("run the shipped arm with
    # TORTOISE_UNDERSCORE_TERMS=0 to keep them distinct"), which is this lane's
    # design. So the ON state gets the BYTE-IDENTITY half of the check here and
    # the collapse is recorded as data, because it is itself a finding: the
    # repair M3 had to build an arm for is now the shipped path.
    _set_switch(False)
    census = {"off": m3.assert_terms_match(
        [m3._sanitise(r["name"]) for r in rows])}
    _set_switch(True)
    census["on"] = _control_identity(rows, m3)
    print(f"terms census: {json.dumps(census)}", flush=True)

    art: dict = {
        "issue": "#13103",
        "measure": ("does Postgres text search hold the shipped recall when fed "
                    "OUR tokeniser? (the quality half of the M4 fulltext-index "
                    "trade-off)"),
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "population_file": "docs/research/2026-11-13-12298-m3-fts-leg/"
                           "population.json",
        "population_digest": pop["digest"],
        "sample": len(rows),
        "ks": list(ks),
        "primary_k": m3.PRIMARY_K,
        "metric": "recall@k of the FTS leg in isolation, paired by population id",
        "pairing": ("every arm reads the SAME pinned population in this ONE "
                    "process with the same ids, so every comparison below is "
                    "paired and tested on discordant pairs only (exact "
                    "two-sided McNemar)"),
        "switch": {"name": UNDERSCORE_ENV,
                   "meaning": "the #12360 `_`-preserving composite OR tail",
                   "default_on_current_main": True,
                   "why_this_matters": (
                       "M3 measured the repaired tokenisation as an arm that "
                       "was NOT shipped (`falkordb_tfidf__tokens_fixed`). Since "
                       "#12360 landed default-ON, the SHIPPED leg is that "
                       "configuration — which is why `falkordb/tokens_on` is "
                       "the baseline to reproduce here, and why the OFF arm is "
                       "the historical one, run only to prove the instrument "
                       "still returns the committed 0.7133.")},
        "terms_census": census,
        "instrument": ("tools/m3_fts_leg_recall.py — arm_falkordb and "
                       "arm_postgres imported verbatim; no arm is "
                       "re-implemented"),
        "arms": {},
        "comparisons": {},
    }

    # ── FalkorDB: the shipped leg, both switch states ────────────────────────
    if args.arm in ("both", "falkordb"):
        stamp = time.strftime("%H%M%S", time.gmtime())
        for on, name in ((False, "falkordb/tokens_off"),
                         (True, "falkordb/tokens_on")):
            _set_switch(on)
            # ⛔ A FRESH graph per arm: `arm_falkordb` refuses a reused one, and
            # it inserts its five #8933 fixture rows at the end of its own call.
            graph = f"m4q_{stamp}_{'on' if on else 'off'}"
            print(f"arm {name} (graph {graph}) …", flush=True)
            art["arms"][name] = m3.arm_falkordb(
                rows, graph, args.namespace, ks)
            art["arms"][name]["switch"] = "on" if on else "off"
            # ⛔ `_summarise` labels the arm `falkordb_tfidf` for BOTH switch
            # states, so `compare()` — which copies `a["arm"]` — would write a
            # comparison that self-describes as "falkordb_tfidf vs
            # falkordb_tfidf" and leave the switch recoverable only from the
            # dict key. Relabel so the artifact says which arm is which.
            art["arms"][name]["arm"] = (
                f"falkordb_tfidf[{art['arms'][name]['switch']}]")

    # ── Postgres: our term list, both switch states, plus its own analyser ───
    if args.arm in ("both", "postgres"):
        native_ranks = {}
        for on in (False, True):
            _set_switch(on)
            label = "on" if on else "off"
            print(f"arm postgres (switch {label}) …", flush=True)
            pg = m3.arm_postgres(rows, args.pg_dsn, ks)
            art["arms"][f"pg/tokens_{label}"] = pg["tokens"]
            art["arms"][f"pg/tokens_{label}"]["switch"] = label
            # Same relabel as the graph arms: two switch states share the
            # `postgres_bm25/tokens` label, which would make the comparison
            # read "… vs …" with no way to tell the states apart but the key.
            art["arms"][f"pg/tokens_{label}"]["arm"] = (
                f"postgres_bm25/tokens[{label}]")
            # native is switch-INDEPENDENT by construction (it sends the raw
            # query, never `production_terms`). Recording it from both passes
            # and comparing the rank maps is the self-check that says so — a
            # difference would mean the arm is not what its name claims.
            if not native_ranks:
                art["arms"]["pg/native"] = pg["native"]
                art["arms"]["pg/native"]["switch"] = "n/a (raw query)"
                native_ranks["first"] = pg["native"]["ranks"]
            else:
                same = pg["native"]["ranks"] == native_ranks["first"]
                art["native_switch_independence"] = {
                    "identical_rank_maps_across_both_passes": same,
                    "note": ("pg/native sends the raw sanitised query and never "
                             "calls production_terms, so the switch cannot move "
                             "it; measured, not assumed"),
                }
                if not same:
                    raise SystemExit(
                        "REFUSED: pg/native moved when the switch flipped — the "
                        "arm is not switch-independent and 'native' would be "
                        "mislabelled.")

    # ── the paired comparisons ───────────────────────────────────────────────
    def cmp(a: str, b: str) -> None:
        if a in art["arms"] and b in art["arms"]:
            art["comparisons"][f"{a}__vs__{b}"] = m3.compare(
                art["arms"][a], art["arms"][b], ks)

    cmp("falkordb/tokens_off", "falkordb/tokens_on")      # baseline reproduction
    cmp("falkordb/tokens_off", "pg/tokens_off")           # same (broken) terms
    cmp("pg/tokens_off", "pg/native")                     # the committed framing
    cmp("pg/tokens_off", "pg/tokens_on")                  # what the `_` repair buys IN PG
    cmp("falkordb/tokens_on", "pg/tokens_on")             # ⭐ the question
    cmp("pg/tokens_on", "pg/native")                      # what our tokeniser still costs

    # ── the TOKENS-CONTROLLED subset ─────────────────────────────────────────
    # ⛔ THE DECLARED BREAK IN THE CONTROL, and it must be reported rather than
    # buried: on a DEGENERATE query `arm_terms` sends the RAW sanitised text
    # because there is no term list of ours to hand over — which is verbatim the
    # `native` arm. Measured on this population: 125 of `pg/tokens_on`'s 300 rows
    # are degenerate, and their rank maps are IDENTICAL to `pg/native`'s. So the
    # full-population delta is diluted by 125 rows on which the two arms are one
    # arm, and the number that answers the question is the one restricted to the
    # rows where our tokeniser actually ran. M3 declared this same break and
    # published its restricted figure beside the full one; so does this lane.
    def restricted(a: str, b: str, *, switch_on: bool) -> None:
        if a not in art["arms"] or b not in art["arms"]:
            return
        # ⛔ THE DEGENERATE SET IS PER SWITCH STATE, and computing it once at
        # call time is how the OFF pair got restricted with the ON pair's set
        # (review cycle 2, P2): the only row whose flag flips is `in_progress`
        # (`m3-000131`), so the OFF pair was measured over 175 rows where its own
        # controlled population is 174, and printed +1.14 where M3's committed
        # subset says +1.15. The switch is therefore set to the state the pair
        # was measured under BEFORE the set is derived — and the result is
        # asserted against the arm's OWN recorded `degenerate_n`, which is what
        # makes the bug unrepeatable rather than merely fixed.
        _set_switch(switch_on)
        deg = {row["id"] for row in rows
               if m3.arm_terms(m3._sanitise(row["name"]))[1]}
        for side in (a, b):
            arm = art["arms"][side]
            recorded = arm.get("degenerate_n")
            recorded_ids = arm.get("degenerate_ids")
            if recorded is not None and recorded != len(deg):
                raise SystemExit(
                    f"REFUSED: the degenerate set derived for "
                    f"TORTOISE_UNDERSCORE_TERMS={'1' if switch_on else '0'} has "
                    f"{len(deg)} rows but arm {side!r} recorded {recorded} — the "
                    f"restricted comparison would be measured over a different "
                    f"population than the arm it restricts.")
            # ⛔ CARDINALITY IS NOT IDENTITY (review cycle 3, P2): a derivation
            # with the right COUNT but different MEMBERS would pass the check
            # above and restrict over the wrong rows — silently, and looking
            # healthy. The per-arm ids are already recorded, so compare the
            # SETS. An earlier cut of this guard claimed the cycle-2 bug was
            # "unrepeatable" on a count check alone, which was an overclaim.
            if recorded_ids and set(recorded_ids) != deg:
                raise SystemExit(
                    f"REFUSED: the degenerate set derived for "
                    f"TORTOISE_UNDERSCORE_TERMS={'1' if switch_on else '0'} has "
                    f"the same size but different MEMBERS than arm {side!r} "
                    f"recorded (derived-only: "
                    f"{sorted(deg - set(recorded_ids))[:3]}, recorded-only: "
                    f"{sorted(set(recorded_ids) - deg)[:3]}) — restricting on "
                    f"it would drop the wrong rows.")
        keep = {row["id"] for row in rows} - deg
        ra = dict(art["arms"][a], ranks={
            i: v for i, v in art["arms"][a]["ranks"].items() if i in keep})
        rb = dict(art["arms"][b], ranks={
            i: v for i, v in art["arms"][b]["ranks"].items() if i in keep})
        out = m3.compare(ra, rb, ks)
        out["n"] = len(keep)
        out["excluded_degenerate"] = len(deg)
        out["switch"] = "on" if switch_on else "off"
        out["note"] = ("restricted to the rows where OUR term builder ran, "
                       "using the degenerate set OF THIS SWITCH STATE; on a "
                       "degenerate query both Postgres arms send the raw "
                       "query, so the full-population delta is diluted by "
                       "rows on which the two arms are one arm")
        art["comparisons"][f"TOKENS-CONTROLLED__{a}__vs__{b}"] = out

    # The break is ASSERTED rather than merely described: if a degenerate row's
    # rank ever differed between the two Postgres arms, then those rows would
    # NOT be one arm and the restricted figure below would be discarding real
    # signal. Refuse instead of publishing a dilution that is not there.
    if "pg/tokens_on" in art["arms"] and "pg/native" in art["arms"]:
        # ⛔ The set this block derives is the ON-state one, and it must SAY so:
        # without this line it inherits whatever the last Postgres loop iteration
        # left in the environment, which happens to be ON today (review cycle 4,
        # P2). `--arm postgres` alone, or a reordered loop, would silently ship
        # the OFF set here — and the resulting `125 of 300` is quoted in the
        # README and the index row, so a wrong set would be a wrong published
        # number with nothing to catch it. The assert below is the catch.
        _set_switch(True)
        _deg = {r["id"] for r in rows
                if m3.arm_terms(m3._sanitise(r["name"]))[1]}
        _on_n = art["arms"]["pg/tokens_on"].get("degenerate_n")
        if _on_n is not None and _on_n != len(_deg):
            raise SystemExit(
                f"REFUSED: the degenerate set derived for the ON state has "
                f"{len(_deg)} rows but `pg/tokens_on` recorded {_on_n} — the "
                f"`degenerate_control_break` block would publish the wrong "
                f"set (it is quoted in the README and the docs index).")
        _t = art["arms"]["pg/tokens_on"]["ranks"]
        _n = art["arms"]["pg/native"]["ranks"]
        _same = sum(1 for i in _deg if _t.get(i) == _n.get(i))
        art["degenerate_control_break"] = {
            "rows": len(_deg),
            "of": len(rows),
            "rank_identical_between_pg_tokens_and_pg_native": _same,
            "verified": _same == len(_deg),
            "meaning": ("on these rows `arm_terms` sends the RAW sanitised "
                        "query (no term list of ours exists), which is "
                        "verbatim the `native` arm — so they are ONE arm and "
                        "the full-population delta is diluted by them"),
            "why_it_matters": ("M3 declared this same break and published the "
                               "restricted figure beside the full one; this "
                               "lane does too, and the restricted number is "
                               "the honest one"),
        }
        if _same != len(_deg):
            raise SystemExit(
                f"REFUSED: {len(_deg) - _same} of {len(_deg)} degenerate rows "
                f"differ in rank between pg/tokens_on and pg/native — those "
                f"rows are then NOT the same arm and restricting them out "
                f"would discard real signal. Re-derive the split before "
                f"publishing a restricted comparison.")

    restricted("falkordb/tokens_on", "pg/tokens_on", switch_on=True)   # the headline
    restricted("falkordb/tokens_on", "pg/native", switch_on=True)      # same, vs the ceiling
    restricted("falkordb/tokens_off", "pg/tokens_off", switch_on=False)  # both broken

    # ── the verdict, in the brief's own terms ────────────────────────────────
    def recall(arm: str) -> float | None:
        a = art["arms"].get(arm)
        return a["recall_by_k"][str(m3.PRIMARY_K)]["recall"] if a else None

    q = art["comparisons"].get("falkordb/tokens_on__vs__pg/tokens_on", {}).get(
        f"k{m3.PRIMARY_K}", {})
    art["verdict"] = {
        "question": ("on the same corpus, queries and relevance judgements, does "
                     "Postgres text search fed OUR tokeniser hold the shipped "
                     "recall?"),
        "recall_at_3": {a: recall(a) for a in (
            "falkordb/tokens_off", "falkordb/tokens_on",
            "pg/tokens_off", "pg/tokens_on", "pg/native")},
        "shipped_vs_postgres": {
            "delta_pts": q.get("delta_pts"),
            "mcnemar_p_two_sided": q.get("mcnemar_p_two_sided"),
            "pg_gained": q.get("only_b"), "pg_lost": q.get("only_a"),
        },
    }

    out = HERE / "artifact.json"
    out.write_text(json.dumps(art, indent=1, sort_keys=True) + "\n")
    print(f"\nwrote {out}\n")
    for name, arm in art["arms"].items():
        print(f"  {name:22s} " + "  ".join(
            f"@{k}={arm['recall_by_k'][str(k)]['recall']:.4f}" for k in ks)
            + f"   {arm['ms_per_query']}ms/q")
    print()
    for name, c in art["comparisons"].items():
        k3 = c[f"k{m3.PRIMARY_K}"]
        print(f"  {name:52s} Δ={k3['delta_pts']:+.2f}pts  "
              f"+{k3['only_b']}/-{k3['only_a']}  p={k3['mcnemar_p_two_sided']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="measure every arm on M3's pinned population")
    r.add_argument("--arm", choices=("both", "falkordb", "postgres"),
                   default="both")
    r.add_argument("--population-file",
                   default=str(M3_DIR / "population.json"),
                   help="M3's pin — read, never rebuilt (#13103 reuses the set)")
    r.add_argument("--namespace", default="m4q_13103")
    r.add_argument("--pg-dsn", default=os.environ.get("M4Q_PG_DSN", ""))
    a = p.parse_args(argv)
    if a.arm in ("postgres", "both") and not a.pg_dsn:
        print("REFUSED: --pg-dsn (or M4Q_PG_DSN) is required for the Postgres "
              "arm — see this module's docstring for the container.",
              file=sys.stderr)
        return 2
    return run(a)


if __name__ == "__main__":
    raise SystemExit(main())
