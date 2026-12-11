"""The `#7949` census block is COMMITTED to a public repo — it carries no graph credentials.

`docs/evidence/7949-capstone/probes/capstone_measure.py::a_row_census` returns the block that
`render_log` embeds WHOLE (the `"a_row_census"` key) into `capstone-measured-<sha>.log`,
which is committed. So every string in that block is public, and the probe is handed a CREDENTIALED
URI (`docker://:pw@host:port/graph` — the fleet lane's own shape; `FalkorProjection.from_uri`
semantics).

ONE invariant with three routes by which it used to leak, kept together because they are the same
failure: **no graph credential ever reaches the artefact, on any of the ways this block can meet
one.** Each arm names the mutation that makes it fail:

1. a `uri` key (even a REDACTED one — traceability is `run.graph`, which the record already carries),
2. a driver/projection exception emitted VERBATIM (`f"{exc}"` quotes the URI it could not reach —
   and a refused connection is the likeliest way this block meets a real exception),
3. `census_reason` losing its userinfo scrub (it is `main()`'s fallback message).

⛔ The failure this file exists for is SILENT and PUBLIC: nothing else reds, and the artefact is
already in git. It is the reason the `#7949` suite could not be deleted wholesale — document pins
measured the artefact, this measures a SECURITY property of the product path that writes it
(`#14948`'s "keep" list; deleted with its host in `#15731`, restored here).

The block is driven through a FAKE projection, so this needs no DB, no container and no network —
the property under test is the block's shape and the scrub, not FalkorDB.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

PROBE = REPO_ROOT / "docs" / "evidence" / "7949-capstone" / "probes" / "capstone_measure.py"

#: The password sentinel every arm below looks for. The URI has the exact shape the probe is
#: actually handed, so a scrub that only strips a URL-shaped `scheme://user:pw@host` arm (and not
#: FalkorDB's empty-user `docker://:pw@host` one) is caught rather than blessed.
CREDENTIALED_URI = "docker://:hunter2@live-v4.internal:6379/capstone_measure_abcd1234"

#: The query table for a graph with NOTHING in it: every `A`-row query answers zero, so the census
#: completes and the assertions below are about the block's SHAPE, never about a thrown row.
_EMPTY_ROWS: dict = {
    "MATCH (a:Object)-[r]->(b:Object) RETURN type(r) AS t, a.objectKind AS ak": [],
    "MATCH (a:Object)-[r]->(b:Object) RETURN type(r) AS t, count(*) AS n": [],
    "MATCH (n:Object) RETURN count(n)": [[0]],
    "WHERE n.pointKind = 'statement' RETURN count(n)": [[0]],
    "AND n.eventId IS NOT NULL RETURN count(n)": [[0]],
    "WHERE n.pointKind = 'statement' RETURN count(DISTINCT n)": [[0]],
    "coalesce(n.is_episodic, false) OR coalesce(n.is_operator, false)": [[0]],
    "coalesce(n.pointKind, 'NULL')": [],
    "RETURN coalesce(n.objectKind, 'NULL') AS k": [],
    "RETURN coalesce(n.eventKind, 'NULL') AS k": [],
    "RETURN n.content, n.pointKind": [],
    "MATCH (n:Subject) RETURN count(n)": [[0]],
    "MATCH (n:Point) RETURN count(n)": [[0]],
    "RETURN type(r) AS t, count(DISTINCT r) AS n": [],
    "WHERE n.pointKind = 'statement'": [[0]],
}


def _probe():
    """The census probe, loaded by path (it is evidence, not an importable package)."""
    spec = importlib.util.spec_from_file_location("capstone_measure_scrub", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeGraph:
    def __init__(self, rows: dict):
        self._rows = rows
        self.queries: list[str] = []

    def query(self, cypher: str):
        self.queries.append(cypher)
        for needle, payload in self._rows.items():
            if needle in cypher:
                return type("R", (), {"result_set": payload})()
        raise AssertionError(f"unexpected query: {cypher}")


def _census_over(monkeypatch, probe, graph, uri: str = CREDENTIALED_URI) -> dict:
    """`a_row_census` with the projection faked — no DB, no container, no network."""
    from tortoise import projection as projection_module

    class _Projection:
        def __init__(self):
            self.g = graph

    monkeypatch.setattr(projection_module.FalkorProjection, "from_uri",
                        classmethod(lambda cls, _uri: _Projection()))
    return probe.a_row_census(uri)


def _assert_no_credentials(text: str) -> None:
    # ⛔ ORDER IS LOAD-BEARING (mutation pass, agent-infra#3442 rule 3): the SPECIFIC claim first.
    # `CREDENTIALED_URI` contains the password, so with the password assert first the URI assert
    # could never be the row that reds — it was unreachable as a distinct failure (measured: a
    # `graph_uri` mutant reddens the password join at what is now the second line and never reaches
    # the first). Specific-first makes BOTH reachable: a leak that carries the whole URI reds the
    # first line, and a leak that carries only the password (any other host) reds the second.
    assert CREDENTIALED_URI not in text, text
    assert "hunter2" not in text, text


def test_the_committed_census_block_never_carries_a_graph_credential(monkeypatch):
    """The one invariant, over the three routes a credential can reach the committed log.

    FAILS IF (1) the block gains a `uri` key, redacted or not; (2) a projection exception is
    emitted verbatim; (3) `census_reason` stops scrubbing userinfo. The artefact is public, so each
    of these is an irreversible disclosure of the graph host, user and password.
    """
    probe = _probe()

    # Route 1 — the block itself, JSON-encoded exactly as `render_log` commits it.
    census = _census_over(monkeypatch, probe, _FakeGraph(_EMPTY_ROWS))
    assert "uri" not in census, (
        "the machine record embeds this dict whole — no URI key, redacted or not"
    )
    blob = json.dumps(census)
    _assert_no_credentials(blob)
    _assert_no_credentials("\n".join(probe.a_row_census_lines(census)))

    # Route 2 — an exception that QUOTES the URI it could not reach. The row must still be NAMED
    # with its cause: a scrub that hides the row is the other defect, not a fix.
    class _Breaks(_FakeGraph):
        def query(self, cypher: str):
            raise RuntimeError(f"ConnectionRefused: could not reach {CREDENTIALED_URI}")

    thrown = _census_over(monkeypatch, probe, _Breaks({}))
    thrown_blob = json.dumps(thrown)
    _assert_no_credentials(thrown_blob)
    assert "UNMEASURED(" in thrown_blob and "ConnectionRefused" in thrown_blob, thrown_blob
    _assert_no_credentials("\n".join(probe.a_row_census_lines(thrown)))

    # Route 3 — `census_reason`, which is `main()`'s only message on a refused connection.
    reason = probe.census_reason(RuntimeError(f"cannot connect to {CREDENTIALED_URI}"))
    _assert_no_credentials(reason)
    assert "***" in reason, reason
    assert reason.startswith("RuntimeError: "), reason
