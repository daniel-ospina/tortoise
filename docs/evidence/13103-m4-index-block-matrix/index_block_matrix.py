"""M4 (#13103) — does a KEPT index block a restore? A FOUR-ARM matrix on ONE payload.

``docs/architecture/SEARCH-ARCHITECTURE.md`` §7 removes the VECTOR index from the graph
(`STORAGE-ARCHITECTURE.md` §12.1c moves it to Postgres) and **KEEPS** the fulltext index — the one
the graph still carries **only where no record text reader is armed** (`SEARCH-ARCHITECTURE.md`
§6.2's STATUS: the pre-`#15597` "decision item 2" was REVERSED by the owner on 2026-12-07, so a
graph with an armed reader builds no fulltext index at all by default;
`tortoise/graph_text_index.py` is the switch).
It then says, of itself, that the block was *"measured for the VECTOR index; whether a
fulltext or range index blocks a restore the same way is not measured in that record"*,
and hands that leg to M4.

``docs/evidence/12766-fulltext-restore/`` settled the fulltext leg and found that it
**does** block (0.405 s restore / 358.9 ms bystander at 20 000 nodes, against a 0.011 s /
8.8 ms index-free floor). ⚠️ That record puts the gap at **~7x**, but it measured the two
indexes on DIFFERENT engines and payloads and says so — the figure is a direction, not a
multiplier, and this record measures **5.45x** like-for-like (see 1. below). Quoting the
~7x as a finding here would repeat the over-read this harness exists to correct. That
record names what it could **not** do, and this harness exists for exactly those gaps:

1. **Its vector comparison row is cross-engine and cross-payload.** #7846 measured the
   vector index on graph module **42201 over a 9.66 MB payload**; #12766 measured fulltext
   on module **42006 over 1.11 MiB**. That record therefore refuses to quote a ratio and
   says the comparison *"supports the direction ... not the multiplier"*. Here all four
   arms run on **one engine and one payload**, so a ratio is a ratio.
2. **It never measured an arm carrying BOTH indexes** — the brief's variant D, and the
   arm that decides whether the kept fulltext cost *adds to* the removed vector cost or is
   *dominated by* it. ⚠️ This one is **not** #12766's own gap: that record never claims to
   have measured it, and nothing anywhere has, which is why it is the first item here that
   this harness had to invent rather than inherit.
3. **Its bystander does not measure *another tenant's query*.** #12766 §10 states the
   residual itself: its single ``PING`` poller *"does not measure other graphs
   specifically"*. A ``PING`` measures serving-ness; the brief's question is whether a
   **query on a different graph** stalls. This bystander issues a real Cypher query
   against a separate graph on its own connection, and reports that latency.

The four arms, all KEPT across ``DUMP -> DEL -> RESTORE``:

    A  noindex          no index at all — the floor
    B  vector-kept      CREATE VECTOR INDEX (the index SEARCH-ARCHITECTURE §7 /
                        STORAGE-ARCHITECTURE §12.1c REMOVES)
    C  fulltext-kept    CREATE FULLTEXT INDEX (the index SEARCH-ARCHITECTURE
                        §7 KEEPS where no record text reader is armed —
                        §6.2's STATUS, `#15597`; see the module docstring)
    D  both-kept        both — the arm nobody has measured

⛔ **The payload carries prose, search keys AND a 384-dim ``vecf32`` embedding in every
arm, including the floor.** That is what makes A/B/C/D like-for-like, and it is also the
realistic Point shape (a real Point has text fields *and* an embedding). It is deliberately
NOT the #12766 payload — those nodes carry no embedding — so **these seconds are not
comparable to that record's seconds**, and both documents say so. What is comparable
across the two is the *shape* of the answer, not the absolute number.

⛔ ``vecf32`` is required, not style: #7846 §1 measured that a plain float-list
``embedding`` is **not indexed at all** (``OPERATIONAL`` index, 0 KNN rows). Every vector
arm gates on a live KNN probe before any timer starts, and refuses (exit 2) otherwise.

Usage::

    python docs/evidence/13103-m4-index-block-matrix/index_block_matrix.py <port> <nodes> \
        [--arms noindex,vector-kept,fulltext-kept,both-kept]

Exit codes: **2** INVALID HARNESS, on any of these — a count word kept against a list
just drifts, so there is none: the server reports no graph module; an index was not
populated before the restore; it did not come back populated after it; the payload did
not come back whole; either bystander probe (QUERY or PING — two INDEPENDENT refusals,
not one) took no successful samples at all; a QUERY probe that LOST samples to an exception
(a partially-failed probe set is not a reading either: the block is the MAX of the survivors,
so a lost probe can only understate it); or, on an INDEX arm, either no bystander
query overlapped the restore window **or** that arm's worst overlapping query was not
above its OWN idle baseline — which is fail-closed for BOTH
"the instrument missed the block" and "the restore was shorter than the 50 ms poll",
i.e. below this instrument's own resolution — **or** that arm's idle BASELINE itself
recorded no query sample (a missing baseline is not a disabled gate) or LOST one to an
exception (the baseline is the DENOMINATOR of every elevation test, so a partial loss
there can only understate it — the one direction that makes a gate pass).

⛔ THE ELEVATION HALF IS NOT REDUNDANT WITH THE COUNT HALF, and a count gate alone was
the record's own defect. Attribution is by OVERLAP, so a probe that completed BEFORE
the block began still counts as an overlapping sample; with a 50 ms poll against a
sub-100 ms restore, every overlapping probe can finish inside the calm before the block,
`query_samples` is non-zero, `worst` is near the idle reading — and the arm prints "no
block" and exits 0. That is a reading GAP reported as a MEASUREMENT, so an index arm
must show elevation over its own baseline or refuse.

A missing reading on the cell a row's verdict rests on — the overlapping QUERY sample,
and on an index arm its elevation over that arm's own idle — is a REFUSAL, never a
proceed. The baseline is part of that set because it is a DENOMINATOR: `idle_baseline()`
refuses a PARTIALLY-lost query set and this comparison refuses a baseline that carries no
reading at all. The PING column is reported OPPORTUNISTICALLY in the sense that no row's verdict
rests on it: it prints "—" whenever no ping overlapped a phase. ⚠️ That is NOT licence to
run without it — an EMPTY PING sample set is its own exit-2 refusal (see the exit codes
above), because a column of "—" from a probe that collected nothing is a missing reading,
not a quiet one.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "12766-fulltext-restore"))

import fulltext_restore_cost as h
import redis

#: Which index kinds each arm carries, and the label each kind is declared on.
ARMS: dict[str, tuple[tuple[str, str], ...]] = {
    "noindex": (),
    "vector-kept": (("VECTOR", "Doc"),),
    "fulltext-kept": (("FULLTEXT", "Doc"),),
    "both-kept": (("VECTOR", "Doc"), ("FULLTEXT", "Doc")),
}
ARM_ORDER = ("noindex", "vector-kept", "fulltext-kept", "both-kept")

#: The bystander's separate tenant graph — deliberately a DIFFERENT graph in the same
#: instance, because "another tenant is stalled" is the thing at stake.
OTHER_GRAPH = "t_13103_other_tenant"
OTHER_NODES = 1_000

#: Idle-baseline window, seconds. Long enough to cover several 50 ms samples.
IDLE_SECONDS = 1.5


class TenantBystander:
    """Another tenant's **query** (and a ``PING``) on its own connection, sampled through
    a whole cycle.

    ⛔ ``socket_timeout`` is far ABOVE any block this harness can measure, so ONE probe
    spans the block and its latency IS the outage (#12766 §4, copied from #7846 §3a for
    the same reason). With a shorter timeout, ``redis-py``'s default ``Retry`` lists
    ``TimeoutError`` in ``supported_errors``, so a blocked probe is silently retried and
    the call RETURNS with the retry-SUMMED wall time — a true number that cannot tell one
    1.5 s stall from four 0.4 s ones. ``socket_connect_timeout`` stays short: a REFUSED
    port is a different diagnosis (the process died, #8270) and must not be read as a block.

    Two independent probes run in parallel on their own connections — a ``PING`` and a
    real Cypher query against a DIFFERENT graph — so one sample set answers both "is the
    instance serving" and "is the other tenant's query being served".
    """

    def __init__(self, port: int):
        self.client = redis.Redis(
            host="127.0.0.1", port=port, decode_responses=True,
            socket_timeout=h.BYSTANDER_TIMEOUT_S, socket_connect_timeout=5.0,
        )
        # ⛔ TWO connections, TWO threads, because the probes must be independently in
        # flight. A single loop that PINGs then QUERYs is a sampling artifact: the PING is
        # the probe that spans the block, so the query issued after it always starts after
        # the block ended and reports ~1 ms — "the other tenant was never stalled" —
        # while the instance was in fact answering nothing. Measured, not reasoned: the
        # first cut of this harness produced exactly that (ping 192.6 ms / query 1.2 ms in
        # the same window) and the query arm was measuring nothing.
        self.client_query = redis.Redis(
            host="127.0.0.1", port=port, decode_responses=True,
            socket_timeout=h.BYSTANDER_TIMEOUT_S, socket_connect_timeout=5.0,
        )
        self.ping_samples: list[tuple[float, float]] = []
        self.query_samples: list[tuple[float, float]] = []
        # ⛔ TWO PROBES, TWO COUNTERS. These run on independent connections in independent threads
        # and the two empty-sample refusals are SEPARATE branches, so one shared counter makes each
        # branch report the other probe's failures too (measured: 6 query + 6 ping printed "12 failed"
        # on the QUERY branch). `failures` stays the SUM, because `bystander_failed_samples` is a
        # committed JSON key in every log and must not change.
        self.ping_failures = 0
        self.query_failures = 0
        self.failures = 0
        self._stop = threading.Event()
        self._ping_thread = threading.Thread(target=self._loop_ping, daemon=True)
        self._query_thread = threading.Thread(target=self._loop_query, daemon=True)

    def _loop_ping(self) -> None:
        while not self._stop.is_set():
            started = time.perf_counter()
            try:
                self.client.ping()
            except Exception:
                self.ping_failures += 1
                self.failures += 1
            else:
                self.ping_samples.append(
                    (started, (time.perf_counter() - started) * 1000)
                )
            time.sleep(0.05)

    def _loop_query(self) -> None:
        cypher = (
            f"MATCH (n:Other) WHERE n.k >= 0 AND n.k < {OTHER_NODES} RETURN count(n)"
        )
        while not self._stop.is_set():
            started = time.perf_counter()
            try:
                self.client_query.execute_command("GRAPH.QUERY", OTHER_GRAPH, cypher)
            except Exception:
                self.query_failures += 1
                self.failures += 1
            else:
                self.query_samples.append(
                    (started, (time.perf_counter() - started) * 1000)
                )
            time.sleep(0.05)

    def __enter__(self) -> TenantBystander:
        self._ping_thread.start()
        self._query_thread.start()
        time.sleep(0.3)
        return self

    def __exit__(self, *_exc) -> bool:
        self._stop.set()
        self._ping_thread.join(timeout=h.BYSTANDER_TIMEOUT_S + 30)
        self._query_thread.join(timeout=h.BYSTANDER_TIMEOUT_S + 30)
        self.client.close()
        self.client_query.close()
        return False

    @staticmethod
    def _stats(samples: list[tuple[float, float]], window=None) -> dict:
        """Latency stats over samples whose SPAN overlaps ``window`` (if given).

        ⚠️ Attribution is by OVERLAP, not by start time: the probe that spans a block
        started BEFORE the block and returns after it, so a start-time filter would
        discard exactly the sample that measured the stall.
        """
        values = [
            latency for started, latency in samples
            if window is None
            or (started <= window[1] and started + latency / 1000 >= window[0])
        ]
        if not values:
            return {"worst": None, "p50": None, "samples": 0}
        ordered = sorted(values)
        return {
            "worst": round(ordered[-1], 1),
            "p50": round(ordered[len(ordered) // 2], 1),
            "samples": len(ordered),
        }

    def summary(self) -> dict:
        ping = self._stats(self.ping_samples)
        query = self._stats(self.query_samples)
        return {
            "bystander_ping_worst_ms": ping["worst"],
            "bystander_ping_p50_ms": ping["p50"],
            "bystander_ping_samples": ping["samples"],
            "bystander_query_worst_ms": query["worst"],
            "bystander_query_p50_ms": query["p50"],
            "bystander_query_samples": query["samples"],
            "bystander_failed_samples": self.failures,
        }

    def phase(self, window) -> dict:
        """What the other tenant saw while ONE phase was in flight."""
        return {
            "ping_worst_ms": self._stats(self.ping_samples, window)["worst"],
            "query_worst_ms": self._stats(self.query_samples, window)["worst"],
            "query_samples": self._stats(self.query_samples, window)["samples"],
        }


def idle_baseline() -> dict:
    """What the bystander sees when the instance has NOTHING in flight — the baseline.

    Taken before every arm, so a busy reading is always read against a same-run baseline
    rather than a number carried from another box or another day.
    """
    with TenantBystander(h.PORT) as bystander:
        time.sleep(IDLE_SECONDS)
    summary = bystander.summary()
    summary["baseline_seconds"] = IDLE_SECONDS
    # ⛔ THE BASELINE IS A DENOMINATOR, and it degrades in TWO shapes with DIFFERENT consequences
    # for a run — so this refuses on both, in that order:
    #   1. NO sample at all -> there is no denominator, not an understated one. Reachable whenever
    #      every probe attempt raises. (`_idle_worst is None` downstream is then a guard against a
    #      malformed argument rather than a live path.)
    #   2. SOME samples lost -> the one place where a lost probe makes a gate EASIER to pass: `worst`
    #      is a MAX over the SURVIVORS, so a lost probe can only UNDERSTATE it, and an understated
    #      baseline is exactly what lets an arm that measured nothing clear `_blocked <= _idle_worst`
    #      and print a `RESTORE blk`. An arm-level partial loss gets the opposite refusal (the arm's
    #      own `query_failures` branch) for the same MAX reason. PING is opportunistic here as
    #      everywhere else, so its partial loss is a stderr note.
    if not bystander.query_samples:
        h._invalid_harness(
            f"the idle-baseline QUERY probe collected NO sample in {IDLE_SECONDS}s "
            f"({bystander.query_failures} failed) — the baseline is the DENOMINATOR of every "
            f"elevation test this run makes, so this run has no denominator at all, which is a "
            f"missing baseline and not a disabled gate"
        )
    if bystander.query_failures:
        h._invalid_harness(
            f"the idle-baseline QUERY probe lost {bystander.query_failures} sample(s) and kept "
            f"{len(bystander.query_samples)} — the baseline is the DENOMINATOR of every elevation "
            f"test this run makes, and a lost probe can only UNDERSTATE its worst reading, which "
            f"would make an arm that measured nothing look blocked"
        )
    if bystander.ping_failures:
        print(
            f"⚠️ idle baseline: the PING probe lost {bystander.ping_failures} sample(s); its "
            f"reading rests on the survivors only (no row's verdict rests on this column)",
            file=sys.stderr,
        )
    return summary


def _rows_count(client, graph: str, cypher: str):
    rows = h._rows(client, graph, cypher)
    return rows[0][0] if rows else None


def build_other_tenant(client) -> None:
    """The bystander's own graph, on a DIFFERENT graph in the same instance.

    ⛔ Built on the RAW client with an LITERAL ``UNWIND`` list, and this is the one place
    in the harness where that is right. ``h.build`` needs the ``falkordb`` writer because
    ``GRAPH.QUERY`` takes no ``CYPHER`` parameter tail on this engine (measured, #12766) —
    but the payload here is a single integer per node, not a 90 000-row ``vecf32`` write,
    and **nothing in it is timed**: this is the bystander's scenery, not a measured arm.
    The literal form keeps the walk's ordinary-word receivers at their baseline (an
    untyped ``writer.query`` here is a surface-guard ratchet row, tools/sdk_privatise.py
    ``--check``) and the same raw shape the probe itself already uses below.
    """
    client.execute_command("GRAPH.QUERY", OTHER_GRAPH, "MATCH (n) DETACH DELETE n")
    for start in range(0, OTHER_NODES, h.BATCH):
        pairs = ",".join(
            f"{{k:{i}}}" for i in range(start, min(start + h.BATCH, OTHER_NODES))
        )
        client.execute_command(
            "GRAPH.QUERY", OTHER_GRAPH,
            f"UNWIND [{pairs}] AS r CREATE (n:Other {{k: r.k}})",
        )


# ── index gates ─────────────────────────────────────────────────────────────

def probe_for(kind: str, client, graph: str, probe_vector: list[float]):
    """The LIVE question each index kind must answer, or the arm refuses.

    Presence is not population: an index can be ``OPERATIONAL`` and answer nothing, which
    is a run that measures no index at all (#7846 §1, #12766 §6).
    """
    if kind == "FULLTEXT":
        return h.fts_hits(client, graph)
    if kind == "VECTOR":
        return h.knn_rows(client, graph, probe_vector)
    return _rows_count(client, graph, "MATCH (n:Num) RETURN count(n)")


def assert_indexes_populated(client, graph: str, kinds, nodes: int, probe_vector, when: str):
    """Every declared index is OPERATIONAL, carries ``nodes`` documents, and ANSWERS."""
    for kind, label in kinds:
        row, _ = h.await_index(client, graph, label, kind, nodes)
        hits = probe_for(kind, client, graph, probe_vector)
        if not hits:
            h._invalid_harness(
                f"{when}: the {kind} index on :{label} is OPERATIONAL with "
                f"{row['numDocuments']} documents but answers NO rows — the index is "
                f"present and not populated, so this arm measures no index"
            )


# ── the cycle ───────────────────────────────────────────────────────────────

def kept_cycle(client, graph: str, arm: str, kinds, nodes: int, probe_vector, baseline):
    """``DUMP -> DEL -> RESTORE`` with the arm's index(es) KEPT across it, timed.

    Unlike #12766's ``cycle`` there is no drop/re-create path here: the brief's table is
    four KEPT variants. The drop-first mitigation is that record's, already measured for
    fulltext and range, and is not re-derived.
    """
    result = {"arm": arm, "nodes": nodes, "kinds": [k for k, _ in kinds], "engine": h.ENGINE}

    with TenantBystander(h.PORT) as bystander:
        time.sleep(0.2)
        started = time.perf_counter()
        payload, result["dump_s"] = h._timed(client.execute_command, "DUMP", graph)
        dump_window = (started, time.perf_counter())
        result["dump_mb"] = round(len(payload) / (1024 * 1024), 2)
        _, result["del_s"] = h._timed(client.execute_command, "DEL", graph)
        restore_started = time.perf_counter()
        _, result["restore_s"] = h._timed(
            client.execute_command, "RESTORE", graph, 0, payload, "REPLACE"
        )
        restore_window = (restore_started, time.perf_counter())
        result["cycle_s"] = round(time.perf_counter() - started, 3)
    # ⚠️ Read the bystander AFTER its thread is joined: the one probe that spans the
    # block is still in flight when the restore returns (#12766 §4).
    result |= bystander.summary()
    # ⛔ PHASE ATTRIBUTION, because the cycle contains TWO operations that block — DUMP
    # and RESTORE — and a whole-cycle number credits neither. In the COMMITTED 20 000-node
    # floor log the dump window costs a 104.8 ms query stall (107.5 ms PING) against a
    # 0.069 s RESTORE: the floor's largest stall is the DUMP of a 10.5 MiB payload, not the
    # restore. (An earlier UNCOMMITTED run of this harness showed the same defect as
    # "109 ms in a 67 ms restore"; the committed figures are above — that pair is in no
    # committed log and must not be cited as one.) Without this split the floor would read
    # as a restore block it does not have, and every index cost would be inflated by it.
    result["during_dump"] = bystander.phase(dump_window)
    result["during_restore"] = bystander.phase(restore_window)
    # ⛔ A DEAD PROBE IS NOT A SHORT RESTORE, so this branch comes FIRST. `_stats` returns
    # `samples: 0` for an empty list, so a query probe that raised on EVERY attempt also
    # satisfies the index-arm WINDOW test below — which would then report "the block fell between
    # polls or the restore is shorter than the 50 ms poll interval": two causes that are both
    # FALSE when the probe is erroring, and it buries the one message that carries the failure
    # count. Chosen above the window test because it reads the WHOLE-CYCLE list, so it cannot
    # pre-empt a legitimate zero-overlap run on a live probe.
    #
    # ⛔ A vacuous reading is a REFUSAL. The guard is an OR over two INDEPENDENT probes (separate
    # connections, separate threads), so the two branches lose DIFFERENT columns — one message
    # claiming "every block column" would be false on either branch taken alone. `_stats` returns
    # `worst: None` on an empty set and `_fmt` renders that as `—`, so what is lost is a READING, not
    # a 0.0. (The `0.0` form lives in #12766's `Bystander.worst_ms` — `max(...) if latencies else
    # 0.0` — so citing that mechanism here was a copy inheritance.) The tenant-query cell is the one
    # the verdict rests on, so it gets its own branch and its own wording.
    if not bystander.query_samples:
        h._invalid_harness(
            f"the other-tenant QUERY probe took no successful samples in arm {arm!r} "
            f"({bystander.query_failures} failed) — the DUMP and RESTORE block columns are the ones that "
            f"rest on it, they would render `—`, and the arm would exit 0 with no reading on the "
            f"cell the verdict rests on"
        )
    # ⛔ AND A PARTIAL SET IS NOT A READING EITHER, so it is refused here too — BEFORE the window
    # and elevation tests below, not after them. An arm that kept one query sample and lost one to
    # an exception passes every EMPTY-SET test in this function and prints a `RESTORE blk` computed
    # from the survivors: the probe that raised is never appended to `query_samples` at all, so
    # `_stats` does not see it and the survivor set looks complete. That understates the block by
    # construction, because the block is the MAX — the probe in flight across the rebuild is the one
    # a client gives up on first, so the lost sample is the most likely one to have been the long
    # one. Placement matters for the DIAGNOSIS, not just the verdict: the elevation test below reads
    # `worst <= own idle` and blames "the probe(s) that overlapped the window did not span the block",
    # which is FALSE when the block's own sample was the one discarded — the 5 000-node fulltext arm
    # (32.6 ms block, 5.9 ms idle) reaches exactly that shape if its block sample is lost, leaving
    # survivors at ~1.2-1.4 ms. So this branch runs first and names the lost samples. PING is
    # opportunistic, so a partial PING loss is REPORTED (stderr, so the committed stdout artifacts
    # stay byte-reproducible) rather than refusing a run whose verdict it cannot move.
    if bystander.query_failures:
        h._invalid_harness(
            f"the other-tenant QUERY probe lost {bystander.query_failures} sample(s) in arm "
            f"{arm!r} and kept {len(bystander.query_samples)} — the block column is the MAX of the "
            f"survivors, so a lost probe can only UNDERSTATE it, and the arm would exit 0 with a "
            f"partial reading on the cell the verdict rests on"
        )
    # ⛔ The empty-sample refusal is SESSION-wide below; an INDEX arm additionally needs a sample
    # IN the restore window, because that is the cell the verdict rests on. Without this an index
    # arm whose block fell between polls would print "—" for its block and still exit 0 — a
    # vacuous pass on the one number that matters, which is the defect class this harness exists
    # to refuse (#7846 §1). A FAST arm (the 5 000-node floor, restore 18 ms) legitimately has zero
    # and is not an index arm, so it is exempt.
    if kinds and result["during_restore"]["query_samples"] == 0:
        h._invalid_harness(
            f"arm {arm!r} restored in {result['restore_s']:.3f}s but NO bystander query overlapped "
            f"the restore window — either the block fell between polls or the restore is shorter "
            f"than the 50 ms poll interval; either way the row cannot be reported as 'no block'"
        )
    # ⛔ A COUNT IS NOT ELEVATION, and this arm is the one that closes the gap the count leaves
    # open. `_stats` attributes by OVERLAP, so a probe that finished BEFORE the block began is
    # still an "overlapping" sample: with a 50 ms poll against a sub-100 ms restore, every
    # overlapping probe can land in the calm before the block, `query_samples` is non-zero and
    # `worst` is at the idle reading — so the count gate passes and the arm prints "no block" for
    # an index it never actually observed under load. An index arm whose worst overlapping query
    # is not ABOVE its own idle baseline has no measurement, only a gap, and refuses.
    if kinds:
        # ⛔ THE BASELINE IS A PARAMETER, NOT `result["idle_baseline"]`: `result` is a plain dict
        # built above and `main` attaches that key only AFTER this returns, so dereferencing it here
        # would raise `KeyError: 'idle_baseline'` — a traceback and exit 1, a CRASH, not the exit-2
        # refusal that reports the reading gap this arm exists to catch. (A `.get()`-shaped first cut
        # would instead be None on EVERY arm and refuse a correct run.) Passed in from `main`'s
        # per-arm `idle_baseline()`, and a None/empty baseline REFUSES rather than disables the gate.
        _idle_worst = (baseline or {}).get("bystander_query_worst_ms")
        _blocked = result["during_restore"]["query_worst_ms"]
        # ⛔ A MISSING BASELINE IS NOT A DISABLED GATE: the comparison below would otherwise print
        # "did not span the block" against "— ms", a cause that is simply FALSE because there is
        # nothing to compare to. ⚠️ This is a GUARD WITH NO LIVE PATH, and saying so is the point:
        # `idle_baseline()` refuses BOTH degraded shapes (no sample, and a partial loss) before it
        # returns, and `main` is its only caller — so a `None` here can only come from a malformed
        # baseline argument. It stays because the alternative is comparing against nothing, and it
        # is never justified by a shape `idle_baseline()` would have refused.
        if _idle_worst is None:
            h._invalid_harness(
                f"arm {arm!r} has NO idle-baseline other-tenant query reading "
                f"({_fmt(_idle_worst)} ms) — the baseline payload carries no sample, so there is "
                f"nothing to compare this arm's block against; a missing baseline is not a "
                f"disabled gate"
            )
        if _blocked is None or _blocked <= _idle_worst:
            h._invalid_harness(
                f"arm {arm!r} kept {sorted(kinds)} but its worst other-tenant query during the "
                f"restore ({_fmt(_blocked)} ms) is NOT above its own idle baseline "
                f"({_fmt(_idle_worst)} ms) — the probe(s) that overlapped the window did not span "
                f"the block (they finished before it began, began after it ended, or nothing "
                f"was rebuilt — which the post-restore population check would catch rather than "
                f"this gate), so this is a "
                f"reading gap, not a 'no block' measurement"
            )
    if not bystander.ping_samples:
        # The PING column is opportunistic (module docstring: no row's verdict rests on it), so
        # losing it alone does not cost the verdict — but it is still a missing reading, and a
        # missing reading is a refusal, never a proceed.
        h._invalid_harness(
            f"the bystander PING probe took no successful samples in arm {arm!r} "
            f"({bystander.ping_failures} failed) — the PING column would render `—` while the arm "
            f"exited 0"
        )
    if bystander.ping_failures:
        print(
            f"⚠️ arm {arm!r}: the bystander PING probe lost {bystander.ping_failures} sample(s); "
            f"its 'PING blk' rests on the survivors only (no row's verdict rests on this column)",
            file=sys.stderr,
        )

    result["nodes_after"] = h.node_count(client, graph)
    if result["nodes_after"] != nodes:
        h._invalid_harness(
            f"arm {arm!r} restored {result['nodes_after']} of {nodes} nodes — the payload "
            f"did not come back whole, so the timings are not about an index rebuild"
        )
    # ⛔ Post-restore population, per index: an index that comes back ABSENT or EMPTY
    # would make the arm's silent assumption ("the index was kept across the restore")
    # false while the timings still printed.
    assert_indexes_populated(client, graph, kinds, nodes, probe_vector, f"after restore, {arm!r}")
    result["indexes_after"] = {}
    for kind, label in kinds:
        row = h._index_of(client, graph, label, kind)
        result["indexes_after"][kind] = {
            "status": row["status"] if row else None,
            "documents": row["numDocuments"] if row else None,
            "terms": row["numTerms"] if row else None,
            "hits": probe_for(kind, client, graph, probe_vector),
        }
    return result


# ── harness ─────────────────────────────────────────────────────────────────

def main(argv) -> int:
    port = int(argv[1])
    nodes = int(argv[2])
    arms = list(ARM_ORDER)
    if "--arms" in argv:
        arms = argv[argv.index("--arms") + 1].split(",")

    h.PORT = port
    client = redis.Redis(
        host="127.0.0.1", port=port, decode_responses=False,
        socket_timeout=h.CLIENT_TIMEOUT_S, socket_connect_timeout=10.0,
    )
    header = h.engine_header(client)
    h.ENGINE |= header["start"]
    header["start"]["payload"] = {
        "embedding_dim": h.EMBEDDING_DIM,
        "text_fields": ["content", "search_keys"],
        "numeric": ["score"],
        "note": "prose + 384-d vecf32 embedding on every node, every arm",
    }
    print(json.dumps(header), flush=True)
    if h.ENGINE.get("graph_module") is None:
        print("no graph module on this server", file=sys.stderr)
        return 2

    build_other_tenant(client)
    # The KNN probe vector is a REAL document's embedding: under cosine similarity its
    # nearest neighbour is that document, so a populated index cannot answer nothing.
    probe_vector = [
        float((0 * 7919 + d * 104729) % 1000) / 1000.0 for d in range(h.EMBEDDING_DIM)
    ]

    results = []
    for arm in arms:
        kinds = ARMS[arm]
        graph = h.prepare(client, nodes, f"m4_{arm.replace('-', '_')}", with_embeddings=True)
        try:
            for kind, _label in kinds:
                h.create_index(client, graph, kind)
            assert_indexes_populated(
                client, graph, kinds, nodes, probe_vector, f"before the restore, {arm!r}"
            )
            # Baseline taken with the graph fully built and indexed but NOTHING in
            # flight, so the busy reading is always read against a same-run baseline.
            baseline = idle_baseline()
            result = kept_cycle(client, graph, arm, kinds, nodes, probe_vector, baseline)
            result["idle_baseline"] = baseline
        finally:
            h._cleanup(client, graph)
        results.append(result)
        print(json.dumps(result), flush=True)

    _summary(results, nodes)
    return 0


def _fmt(value, suffix=""):
    return "—" if value is None else f"{value:.1f}{suffix}"


def _summary(results, nodes: int) -> None:
    by_arm = {r["arm"]: r for r in results}
    floor = by_arm.get("noindex")
    print(f"\n=== {nodes} nodes · engine graph module {h.ENGINE.get('graph_module')} "
          f"· payload {results[0]['dump_mb'] if results else '?'} MiB ===")
    # ⛔ ONE BASELINE LINE PER ARM, NEVER `results[0]`'s FOR ALL FOUR. The baseline is taken
    # before EACH arm's cycle (see `idle_baseline()`), and the 'vs idle' ratio must divide by the
    # reading for the arm it names. Printing only the first arm's line is what let a reader of an
    # earlier version of this log compute 133x where the record says 118x — the log's own footer
    # yielding a denominator the record does not use. The JSON lines always carried all four;
    # only the rendered footer was lossy.
    print("idle baseline (nothing in flight), taken per arm BEFORE that arm's cycle —")
    print("'vs idle' on an arm must divide by THAT arm's line, never by one shared denominator:")
    for arm in ARM_ORDER:
        r = by_arm.get(arm)
        if not r:
            continue
        baseline = r.get("idle_baseline") or {}
        print(f"  {arm:15s} ping {baseline.get('bystander_ping_p50_ms')} ms p50 / "
              f"{baseline.get('bystander_ping_worst_ms')} ms worst · "
              f"other-tenant query {baseline.get('bystander_query_p50_ms')} ms p50 / "
              f"{baseline.get('bystander_query_worst_ms')} ms worst")
    print()
    header = (
        f"{'arm':15s} {'DUMP':>8s} {'RESTORE':>9s} {'cycle':>8s} "
        f"{'DUMP blk':>9s} {'RESTORE blk':>12s} {'PING blk':>9s} {'cycle samples':>13s}"
    )
    print(header)
    print("-" * len(header))
    for arm in ARM_ORDER:
        r = by_arm.get(arm)
        if not r:
            continue
        print(
            f"{arm:15s} {r['dump_s']:7.3f}s {r['restore_s']:8.3f}s {r['cycle_s']:7.3f}s "
            f"{_fmt(r['during_dump']['query_worst_ms']):>9s} "
            f"{_fmt(r['during_restore']['query_worst_ms']):>12s} "
            f"{_fmt(r['during_restore']['ping_worst_ms']):>9s} "
            f"{r['bystander_query_samples']:13d}"
        )
    print()
    print("'DUMP blk' / 'RESTORE blk' = worst OTHER-TENANT QUERY latency (ms) whose probe")
    print("overlapped that phase; 'PING blk' = the same for PING in the RESTORE phase.")
    # ⛔ 'cycle samples' IS NOT THE COUNT THE BLOCK COLUMNS REST ON, and the unlabelled `samples`
    # let a log-only reader pair 1870.3 ms with "samples 12" when that row's RESTORE reading came
    # from ONE overlapping probe. This record's README §3 says this in prose; the table a reader
    # actually reads did not.
    print("'cycle samples' = the WHOLE-CYCLE bystander set; the block columns rest on")
    print("`during_restore`'s own query_samples (0-2, this record's README §3) and")
    print("`during_dump`'s (1-3 in every committed arm; the README §3 states no bound for it),"
          " never this.")
    print()
    for arm in ARM_ORDER:
        r = by_arm.get(arm)
        if not r or not floor or arm == "noindex":
            continue
        floor_blk = floor["during_restore"]["query_worst_ms"]
        blk = r["during_restore"]["query_worst_ms"]
        ratio = (blk / floor_blk) if (blk and floor_blk) else None
        print(
            f"{arm}: restore {r['restore_s']:.3f}s vs floor {floor['restore_s']:.3f}s "
            f"({r['restore_s'] / max(floor['restore_s'], 1e-9):.1f}x); "
            f"other-tenant query blocked {_fmt(blk)}ms during RESTORE vs floor "
            f"{_fmt(floor_blk)}ms" + (f" ({ratio:.1f}x)" if ratio else "") +
            f"; {_fmt(r['during_restore']['query_worst_ms'])}ms of a "
            f"{r['restore_s'] * 1000:.0f}ms restore"
        )


if __name__ == "__main__":
    sys.exit(main(sys.argv))
