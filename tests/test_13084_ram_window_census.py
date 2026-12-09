"""#13084 — the census tool's refusals and its rebuild, pinned without a store.

The measurement halves are covered by `test_13084_demand_census.py` (the ledger
fold) and by the run recorded on the PR (the restore probe against a lane
container). What must not drift here is the set of things the tool REFUSES to do
(a union of tenants, an unconfirmed graph rebuild, a census whose ledger does not
exist — an unmeasurable census must never exit 0, #13102 F5) and the ONE
destructive step it takes: `--restore-probe` must never DELETE the graph's key,
and a payload the engine rejects must leave that key intact (#13102 F2).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(REPO))
if str(REPO / "tools") not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(REPO / "tools"))

import ram_window_census as census  # noqa: E402


def test_a_ledger_without_a_tenant_is_a_usage_error(capsys):
    """`f` and the mix are PER TENANT; a pooled read is a wrong number."""
    assert census.main(["--ledger", "/tmp/whatever.jsonl"]) == census.EXIT_USAGE
    err = capsys.readouterr().err
    assert "PER TENANT" in err


def test_the_restore_probe_refuses_without_an_exact_confirm(tmp_path, capsys):
    """The probe REWRITES the measured graph's key: a dry run names its confirm."""
    out = tmp_path / "r.json"
    rc = census.main(["--restore-probe", "--graph-uri", "docker://h:1/g",
                      "--graph", "g", "--json"])
    assert rc == census.EXIT_UNMEASURABLE
    payload = json.loads(capsys.readouterr().out)
    assert payload["cold_restore"]["dry_run"] is True
    assert "--confirm-graph 'g'" in payload["cold_restore"]["error"]
    # and the recorded reference is quoted as CONTEXT, never as this graph's figure
    assert (payload["cold_restore"]["recorded_reference"]["index_dropped_s"]
            == 0.03)
    assert not out.exists()


def test_a_restore_probe_without_a_graph_uri_is_a_usage_error(capsys):
    assert census.main(["--restore-probe", "--graph", "g"]) == census.EXIT_USAGE
    assert "requires --graph-uri" in capsys.readouterr().err


def test_a_missing_ledger_is_unmeasurable_not_a_silent_success(tmp_path, capsys):
    """#13102 F5: a census that measured NOTHING must not exit 0 and print nothing.

    ``_ledger_section`` returns ``{"error": ...}`` for a path that does not
    exist; it was merged into the report and then only ``cold_restore`` was
    inspected, so ``--ledger /nope.jsonl`` exited ``EXIT_OK`` with ZERO stdout
    lines in human mode — the same "a missing file is not a zero reading" rule
    the fold asserts, broken one layer up.

    Mutation this REDs: restore the cold-restore-only check (or drop the error
    print) — the exit code becomes 0 and/or the render is empty.
    """
    missing = tmp_path / "nope.jsonl"
    assert census.main(["--ledger", str(missing), "--tenant", "t1"]) == \
        census.EXIT_UNMEASURABLE
    out = capsys.readouterr().out
    assert "no ledger at" in out, out

    # the same error is reported (and the exit code unchanged) under --json
    assert census.main(["--ledger", str(missing), "--tenant", "t1",
                        "--json"]) == census.EXIT_UNMEASURABLE
    payload = json.loads(capsys.readouterr().out)
    assert "no ledger at" in payload["error"]


def test_the_human_render_prints_the_seed_holes_beside_n_a(tmp_path, capsys):
    """`n/a` alone cannot be told from "no traversals recorded yet" (#13102 F).

    `n/a` here is a property of the FIXTURE (its one traversal carries
    `seed: None`, the no-start-key shape), not of the tree — `recall_subgraph`
    records its start key since #15546 (see the tool's own limits). What the
    operator must be able to see is WHY a given rate is missing, which is the
    hole count. It used to be json-only, while the docstring promised it beside
    the rate.

    Mutation this REDs: drop the `seed holes` print from the human branch (it
    was json-only until this fix) — the assertion below finds a bare `n/a`.
    """
    ledger = tmp_path / "l.jsonl"
    ledger.write_text(
        json.dumps({"event": "query", "kind": "traversal", "label": "Point",
                    "returned": 2, "seed": None,
                    "at": "2026-11-16T10:00:00+00:00", "tenant": "t1"}) + "\n",
        encoding="utf-8")

    assert census.main(["--ledger", str(ledger), "--tenant", "t1"]) == 0
    out = capsys.readouterr().out
    assert "seed hit rate   : n/a" in out
    assert "seed holes" in out, out
    assert "1 traversal(s) with no seed key" in out, out


# ── the destructive branch: NO DEL, and a rejected payload leaves the key ──

class _RestoreProbeClient:
    """The probe's client, faked: records every command that touches the key.

    ``restore_error`` makes the engine's ``RESTORE`` raise, which is the case the
    pre-fix probe turned into DATA LOSS: it had already issued ``DEL`` and the
    payload lived only in the discarded stack frame.
    """

    def __init__(self, *, restore_error: Exception | None = None,
                 payload: object = b"PAYLOAD",
                 dump_error: Exception | None = None,
                 list_error: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self._restore_error = restore_error
        self._payload = payload
        self._dump_error = dump_error
        self._list_error = list_error
        self.closed = False

    def execute_command(self, *args):
        self.calls.append(args)
        if self._list_error is not None:
            raise self._list_error
        return [b"g"]  # GRAPH.LIST -> the graph exists

    def dump(self, graph):
        self.calls.append(("DUMP", graph))
        if self._dump_error is not None:
            raise self._dump_error
        return self._payload

    def delete(self, graph):  # recorded, then asserted ABSENT
        self.calls.append(("DEL", graph))

    def restore(self, graph, ttl, payload, **kwargs):
        self.calls.append(("RESTORE", graph, ttl, payload, kwargs))
        if self._restore_error is not None:
            raise self._restore_error

    def close(self):
        self.closed = True


def _install_probe(monkeypatch, client):
    monkeypatch.setattr(census, "_endpoint",
                        lambda _uri: type("EP", (), {"graph_name": None})())
    monkeypatch.setattr(census, "_connection", lambda _ep: (client, object()))


def _probe(monkeypatch, client, capsys, *, extra=()):
    _install_probe(monkeypatch, client)
    rc = census.main(["--restore-probe", "--graph-uri", "docker://h:1/g",
                      "--graph", "g", "--confirm-graph", "g", "--json",
                      *extra])
    return rc, json.loads(capsys.readouterr().out)


def test_the_restore_probe_NEVER_deletes_the_graph(monkeypatch, capsys):
    """#13102 F2 (P1): a measurement must not DEL a tenant's graph to time it.

    `RESTORE` validates the payload's RDB version and checksum BEFORE it creates
    the key, so `RESTORE … REPLACE` rebuilds in place and a rejected payload
    leaves the live graph untouched — the reason the separate `DEL` was removed.

    Mutation this REDs: put `client.delete(graph)` back before the restore (the
    pre-fix shape) — a `("DEL", "g")` call is recorded and the assertion fails.
    """
    client = _RestoreProbeClient()
    rc, report = _probe(monkeypatch, client, capsys)

    assert rc == census.EXIT_OK
    verbs = [c[0] for c in client.calls if c[0] != "GRAPH.LIST"]
    assert "DEL" not in verbs, f"the probe deleted the graph: {client.calls}"
    restore = next(c for c in client.calls if c[0] == "RESTORE")
    assert restore[4].get("replace") is True, (
        "RESTORE must carry replace=True; without it a live key makes every "
        f"rebuild fail: {restore}")
    cold = report["cold_restore"]
    assert cold["rebuild"] == "restore-replace"
    # an absent step is not a zero-second step
    assert cold["del_s"] is None
    assert cold["bytes"] == len(b"PAYLOAD")
    assert client.closed, "the probe must still close its client"


def test_a_CRASH_between_DUMP_and_RESTORE_leaves_the_graph(monkeypatch):
    """THE REVIEWER'S FALSIFIER (#13102 P1-5): a kill in the window is survivable.

    The pre-fix shape was `DUMP` → `DEL` → `RESTORE`, all in memory: a kill, an
    OOM or a dropped connection after the `DEL` left the graph **deleted with no
    on-disk copy** — irrecoverable, and `--confirm-graph` guards a typo, not a
    crash. The probe now issues **no `DEL` at all** (`RESTORE … REPLACE` against
    the live key, checksum validated before the key is touched), so the crash
    this test simulates — the process dying at the restore call, as a
    `BaseException` (what a SIGINT/OOM-kill looks like to Python, and what
    ``except Exception`` would not swallow) — leaves the graph exactly as it was.

    Asserted on the CLIENT, not on the report: a crash produces no report, and the
    property that matters is that no command in the recorded trace mutates or
    removes the key before the engine has validated the payload.
    """
    client = _RestoreProbeClient(restore_error=KeyboardInterrupt())
    _install_probe(monkeypatch, client)

    with pytest.raises(KeyboardInterrupt):
        census._restore_probe("docker://h:1/g", "g", "g")

    verbs = [c[0] for c in client.calls]
    assert "DEL" not in verbs, client.calls            # nothing was destroyed
    assert "DUMP" in verbs and "RESTORE" in verbs      # …and the crash is where we say
    assert client.closed, "the client is closed even on a hard exit"


def test_the_human_render_says_why_there_is_no_del_figure(monkeypatch, capsys):
    """A bare `del None` would read as a broken measurement, not as a REPLACE."""
    client = _RestoreProbeClient()
    _install_probe(monkeypatch, client)
    assert census.main(["--restore-probe", "--graph-uri", "docker://h:1/g",
                        "--graph", "g", "--confirm-graph", "g"]) == \
        census.EXIT_OK
    out = capsys.readouterr().out
    assert "in place" in out, out
    assert "None" not in out, out


def test_a_rejected_payload_is_UNMEASURABLE_and_keeps_the_graph(monkeypatch,
                                                                capsys):
    """#13102 F2 (P1): the pre-fix probe turned this into an unrecoverable loss.

    `payload` lived only in a local, `DEL` had already run, and there was no
    `except` — the engine's error escaped `main` as a traceback (exit 1, a number
    the tool does not own) with the only copy of the graph discarded with the
    stack frame.

    Mutation this REDs: drop the `except` around `client.restore(...)` — the
    exception escapes `main` and the test raises instead of reading exit 3.
    """
    client = _RestoreProbeClient(
        restore_error=RuntimeError("Bad data format"))
    rc, report = _probe(monkeypatch, client, capsys)

    assert rc == census.EXIT_UNMEASURABLE
    assert "DEL" not in [c[0] for c in client.calls], client.calls
    cold = report["cold_restore"]
    assert "Bad data format" in cold["error"], cold
    assert cold["graph"] == "g"
    assert cold["bytes"] == len(b"PAYLOAD")
    assert client.closed
    # and the human render prints the failure rather than nothing
    client2 = _RestoreProbeClient(
        restore_error=RuntimeError("Bad data format"))
    _install_probe(monkeypatch, client2)
    assert census.main(["--restore-probe", "--graph-uri", "docker://h:1/g",
                        "--graph", "g", "--confirm-graph", "g"]) == \
        census.EXIT_UNMEASURABLE
    assert "Bad data format" in capsys.readouterr().out


def test_a_decoded_payload_is_refused_before_anything_is_written(monkeypatch,
                                                                capsys):
    """A `str` DUMP reply cannot pass `RESTORE`'s binary checksum.

    The client is built with `decode_responses=True`, so a payload that arrives
    decoded is refused BEFORE the restore call — with the live key untouched —
    instead of being sent on to fail (or, under the pre-fix `DEL`-first shape,
    to lose the graph).
    """
    client = _RestoreProbeClient(payload="decoded-not-bytes")
    rc, report = _probe(monkeypatch, client, capsys)

    assert rc == census.EXIT_UNMEASURABLE
    verbs = [c[0] for c in client.calls]
    assert "RESTORE" not in verbs and "DEL" not in verbs, client.calls
    assert "not bytes" in report["cold_restore"]["error"]


def test_a_transport_failure_on_DUMP_is_unmeasurable_and_never_a_traceback(
        monkeypatch, capsys):
    """#13102 review F2: a transport error is a READING, not exit 1.

    Pre-fix, `client.dump(graph)` sat OUTSIDE every handler (`_restore_probe`
    provided only a `finally:`), so a `ConnectionError`/timeout escaped `main()`
    as a traceback with exit 1 — a status this tool never answers with (0/2/3)
    and the opposite of its own contract ("reported as a MEASUREMENT that could
    not be taken … never as a traceback"). The double raises, which is the only
    way the suite can see the shipped path: `main()` inspects the section's
    `error` key and cannot observe an exception at all.
    """
    client = _RestoreProbeClient(dump_error=ConnectionError("socket closed"))
    rc, report = _probe(monkeypatch, client, capsys)

    assert rc == census.EXIT_UNMEASURABLE
    cold = report["cold_restore"]
    assert "socket closed" in cold["error"], cold
    assert "unchanged" in cold["error"], cold
    verbs = [c[0] for c in client.calls]
    assert "RESTORE" not in verbs and "DEL" not in verbs, client.calls
    assert client.closed


def test_a_transport_failure_on_GRAPH_LIST_is_unmeasurable_too(
        monkeypatch, capsys):
    """The other un-handled read (#13102 review F2), and the step is NAMED."""
    client = _RestoreProbeClient(list_error=TimeoutError("timed out"))
    rc, report = _probe(monkeypatch, client, capsys)

    assert rc == census.EXIT_UNMEASURABLE
    cold = report["cold_restore"]
    assert "GRAPH.LIST" in cold["error"], cold
    assert "timed out" in cold["error"], cold
    # it failed before the DUMP, so nothing was even read for a payload
    assert [c[0] for c in client.calls] == ["GRAPH.LIST"], client.calls


def test_an_unreachable_instance_is_unmeasurable_not_a_traceback(monkeypatch,
                                                                capsys):
    """The CONNECT and the URI resolution are inside a handler too (#13102 F2).

    A malformed `--graph-uri` or a missing driver raised out of `_endpoint` /
    `_connection` — both called outside `try:` pre-fix.
    """
    monkeypatch.setattr(census, "_endpoint",
                        lambda _uri: type("EP", (), {"graph_name": None})())

    def _boom(_ep):
        raise OSError("no route to host")

    monkeypatch.setattr(census, "_connection", _boom)
    rc = census.main(["--restore-probe", "--graph-uri", "docker://h:1/g",
                      "--graph", "g", "--confirm-graph", "g", "--json"])
    report = json.loads(capsys.readouterr().out)

    assert rc == census.EXIT_UNMEASURABLE
    assert "no route to host" in report["cold_restore"]["error"], report

    monkeypatch.setattr(census, "_endpoint", _boom)
    rc = census.main(["--restore-probe", "--graph-uri", "not-a-uri",
                      "--graph", "g", "--confirm-graph", "g", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert rc == census.EXIT_UNMEASURABLE
    assert "no route to host" in report["cold_restore"]["error"], report


def test_the_help_text_does_not_advertise_the_DEL_the_probe_removed(capsys):
    """`--help` is the operator's only description of the destructive step.

    #13102 F2 removed the `DEL`, so the flag now does `DUMP` -> `RESTORE ...
    REPLACE` against the LIVE key. A help string still reading `DUMP/DEL/RESTORE`
    (the shape it had before `48d0f216b5` and still had at `2b702f3e6b`, until
    `ca307943d4`) tells an operator the probe deletes the graph's key first — the
    exact hazard the fix removed, and enough to stop a cautious operator running
    a probe that is now safe. `ca307943d4` corrected the text without an
    assertion, so nothing stopped it drifting back: the docstring at the top of
    `_restore_probe`, the rendered JSON (`del: n/a`) and this help line are the
    same claim, and pinning the text is what keeps the claim single-sourced.
    """

    with pytest.raises(SystemExit) as exc:
        census.main(["--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    # `--restore-probe` appears twice: in the usage synopsis and on the option's
    # own help line. The CLAIM lives on the help line, so grade the joined text
    # of every line that carries the flag.
    probe_lines = [ln for ln in text.splitlines() if "--restore-probe" in ln]
    assert len(probe_lines) >= 2, text
    joined = " ".join(probe_lines)
    assert "DUMP" in joined and "REPLACE" in joined, joined
    # The word DEL is allowed ONLY as the negation ("NO DEL"); any other mention
    # is the pre-fix claim that the probe deletes the graph's key.
    assert "DEL" not in re.sub(r"no\s+del", "", joined, flags=re.IGNORECASE).upper(), joined


# ── the STOCK census: the denominator, and the ledger refusing it ────────────

class _StockGraph:
    """The per-label key enumeration, faked: one graph per label, per label."""

    def __init__(self, keys: dict[str, list], *, limit_rows: int | None = None,
                 raises_for: str | None = None) -> None:
        self.keys = keys
        self.limit_rows = limit_rows
        self.raises_for = raises_for
        self.queries: list[tuple[str, str]] = []

    def ro_query(self, cypher, **kwargs):
        """The READ-ONLY verb, which is the only one the tool may use here.

        ⛔ A fake exposing `query` alone would pass a tool that dispatched the
        MINTING `GRAPH.QUERY` for a pure read, so this name IS the contract: the
        census asks `ro_query`, and a regression to `query` raises
        `AttributeError` here instead of silently going green.
        """
        label = re.search(r"MATCH \(n:(\w+)\)", cypher).group(1)
        self.queries.append((label, cypher))
        # ⛔ THE CONTRACT IS ENFORCED BY THE FAKE, not by asserting the generated
        # text: the tool must enumerate each label by ITS OWN contract key
        # (`read_ledger.KEY_FIELDS`), and a tool that asked for the wrong
        # property gets no rows here — so the count below is the assertion.
        from tortoise import read_ledger
        if f"n.{read_ledger.KEY_FIELDS[label]}" not in cypher:
            return type("R", (), {"result_set": []})()
        if label == self.raises_for:
            raise RuntimeError("query refused")
        limit = (kwargs.get("params") or {}).get("limit")
        rows = self.keys.get(label, [])
        if self.limit_rows is not None and label.startswith("Point"):
            # A label over the cap: the tool asks for limit+1 to DETECT that.
            rows = [f"p{i + 1}" for i in range(limit)] + ["OVER"]
        return type("R", (), {"result_set": [(k,) for k in rows]})()


def _stock_argv(ledger: Path, *extra: str) -> list[str]:
    return ["--record-stock", "--graph-uri", "docker://h:1/g", "--graph", "g",
            "--tenant", "t1", "--ledger", str(ledger), *extra]


def test_record_stock_writes_the_denominator_and_reports_a_partial_census(
        tmp_path, capsys, monkeypatch):
    """`record_stock` had NO caller, so the seed rate's denominator was empty.

    This is that caller (#15546). It must be an OPERATOR step, it must register
    every label's CONTRACT key (`read_ledger.KEY_FIELDS` — the fold's own
    declaration, so the two cannot disagree), and an enumeration that stopped at
    the cap must read as PARTIAL rather than as the whole population.

    Mutation this REDs: drop the `record_stock` call (recorded becomes 0 while
    the graph enumerated keys), or drop the truncation append (a capped label
    reads as a complete one).
    """
    from tortoise import read_ledger

    ledger = tmp_path / "l.jsonl"
    graph = _StockGraph({"Point": ["p1", "p2"], "Subject": ["s1"]},
                        limit_rows=3)
    client = type("C", (), {"close": lambda self: None})()
    monkeypatch.setattr(census, "_endpoint", lambda uri: type(
        "E", (), {"graph_name": "g"})())
    monkeypatch.setattr(census, "_connection", lambda _ep: (client, graph))

    assert census.main(_stock_argv(ledger, "--stock-limit", "2", "--json")) == 0
    report = json.loads(capsys.readouterr().out)["stock"]
    assert graph.queries, "the enumeration never ran"
    assert report["recorded"] == report["enumerated"] == 3, report
    assert report["shortfall"] == 0, report
    assert report["per_label"]["Point"] == 2, report
    # Point returned limit+1 rows -> PARTIAL, said out loud.
    assert report["truncated"] == ["Point"], report
    # …and a CAP is not a FAILURE: nothing refused a query here.
    assert report["failed"] == {}, report

    lines = [json.loads(ln) for ln in
             ledger.read_text().splitlines() if ln.strip()]
    stock = {(rec["label"], rec["key"]) for rec in lines
             if rec.get("event") == read_ledger.EVENT_STOCK}
    assert stock == {("Point", "p1"), ("Point", "p2"), ("Subject", "s1")}, stock
    assert all(rec["tenant"] == "t1" for rec in lines
               if rec.get("event") == read_ledger.EVENT_STOCK)


def test_a_ledger_that_REFUSES_stock_is_reported_not_rendered_as_a_small_census(
        tmp_path, capsys, monkeypatch):
    """The stock sweep can exhaust the ledger's byte bound and end recording.

    `read_ledger` stops at `TORTOISE_READ_LEDGER_MAX_BYTES`, so `record_stock`
    returns False and the write is DROPPED. Rendering the enumerated counts under
    a "recorded" headline makes a refused write look like a smaller population —
    and, worse, it is the instrument silently disabling itself. The shortfall is
    therefore a first-class field and a printed warning.

    Mutation this REDs: return `recorded < enumerated` without `shortfall`, or
    delete the ⚠️ line — the operator then re-reads a short stock as a clean one.

    ⛔ AND A TOTAL REFUSAL IS UNMEASURABLE, not a smaller census: here every key
    is enumerated and NONE lands, so the stock those rates divide by does not
    exist at all. That case exits `EXIT_UNMEASURABLE` — a runbook reads the exit
    status, and 0 would tell it the graph was genuinely empty.

    Mutation this REDs: drop the `enumerated and not recorded` arm from
    `_stock_section` — the exit status then says "measured" over an empty
    denominator.
    """
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("", encoding="utf-8")  # exists, so only the STOCK fails
    graph = _StockGraph({"Point": ["p1", "p2"]})
    client = type("C", (), {"close": lambda self: None})()
    monkeypatch.setattr(census, "_endpoint", lambda uri: type(
        "E", (), {"graph_name": "g"})())
    monkeypatch.setattr(census, "_connection", lambda _ep: (client, graph))
    from tortoise import read_ledger
    monkeypatch.setattr(read_ledger, "record_stock", lambda *a, **k: False)

    assert census.main(_stock_argv(ledger)) == census.EXIT_UNMEASURABLE
    out = capsys.readouterr().out
    # ⛔ The operator must learn WHAT TO CHANGE, not that a sentence exists:
    # the environment variable the remedy is "raise or rotate" is the datum.
    assert "TORTOISE_READ_LEDGER_MAX_BYTES" in out, out


def test_a_REFUSED_enumeration_is_reported_as_its_own_cause_not_as_the_cap(
        tmp_path, capsys, monkeypatch):
    """A query that did not RUN is not a label that hit `--stock-limit`.

    Both findings leave the stock PARTIAL, so folding them into one list looked
    harmless — but the render then asserted one CAUSE for both and told the
    operator a `RuntimeError` had hit a 1,000,000-key cap it never came near.
    The remedy differs: raise the cap, versus fix permissions/the engine.

    Mutation this REDs: append a `label:Exc` string to `truncated` again instead
    of recording it in `failed` — the ⚠️ line then claims a cap.
    """
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("", encoding="utf-8")
    graph = _StockGraph({"Point": ["p1"]}, raises_for="Object")
    client = type("C", (), {"close": lambda self: None})()
    monkeypatch.setattr(census, "_endpoint", lambda uri: type(
        "E", (), {"graph_name": "g"})())
    monkeypatch.setattr(census, "_connection", lambda _ep: (client, graph))

    assert census.main(_stock_argv(ledger, "--json")) == census.EXIT_UNMEASURABLE
    out = capsys.readouterr().out
    report = json.loads(out)["stock"]
    assert report["failed"] == {"Object": "RuntimeError"}, report
    assert report["truncated"] == [], report
    # ⛔ UNMEASURABLE, not a measured empty stock: a query that did not run is
    # not a graph with no keys, and the tool's own rule is that a census which
    # measured nothing must never exit 0 (#13102 F5).
    assert "Object" in report["error"], report["error"]
    assert "RuntimeError" in report["error"], report["error"]
