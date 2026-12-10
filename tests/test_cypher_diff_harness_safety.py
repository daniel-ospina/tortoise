"""The Cypher differential harness's safety guards: never wipe a foreign graph, never
inherit a store target from the environment, never print a credential.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), not a new suite. It replaces
`tests/test_13098_cypher_inventory.py` (5,045 lines, 138 tests, 83.35 s measured
locally), which was overwhelmingly a census pin over the tool's own bookkeeping. The
sibling survivor `tests/test_cypher_inventory_write_safety.py` holds the `--render`
destructive-write refusals; THIS file holds the three invariants in that suite that are
category A under `#14948`'s own ruling and that nothing else grades — the tool
`tools/cypher_diff_harness.py` (unchanged by this PR) runs against a real FalkorDB lane
and a real Postgres in `.github/workflows/cypher-diff.yml` on every push to main:

1. **The seed DETACH-DELETEs every `:Point` in its target**, so `_refuse_a_foreign_graph`
   must run BEFORE that statement, and it must do so from the CALL SITE: `#13098`'s own
   review measured that calling the guard directly stays green when the call is replaced
   with `pass`. A mistyped `--graph-name`, or a target inherited from the environment,
   would otherwise wipe a live graph.
2. **No target may come from the environment.** Both defaults used to fall back to the
   PRODUCT's own stores while the seed deleted that graph's `:Point` rows and rewrote its
   tenant's `public.point` rows — so a bare invocation in a developer shell could wipe the
   store that shell pointed at. Parametrised per axis because the guard is
   `if not graph_uri or not record_dsn`: with both omitted, a regression that restores the
   OTHER axis from the environment is invisible (measured).
3. **The exit code is a verdict, and a crash must not be able to forge one.** `1` means "the
   diff is NON-EMPTY" — which is exactly what `.github/workflows/cypher-diff.yml`'s mismatch
   step asserts (`if [ "$rc" -ne 1 ] … exit 1`), so an escaping exception used to SATISFY
   the assertion the job exists for. `2` = could not run, `3` = no verdict (`--list`,
   `--bench`); `0` means "the two forms agree", which a timing run must never say.
4. **A DSN must never reach stdout.** `_redact` split on the FIRST `@`, so
   `postgresql://u:p@ssw0rd@h/db` printed `ssw0rd` — the tail of a working credential, in
   CI logs, on every run. `@` is legal unencoded in a password and libpq/redis-py split
   userinfo at the LAST one.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tools import cypher_diff_harness as harness  # noqa: E402


class _FakeGraph:
    """A graph that reports its labels and its Point ids — nothing else is read."""

    def __init__(self, labels, ids):
        self.labels, self.ids = labels, ids

    def query(self, statement):
        if "UNWIND labels" in statement:
            return SimpleNamespace(result_set=[(label,) for label in self.labels])
        return SimpleNamespace(result_set=[(i,) for i in self.ids])


def test_a_graph_this_harness_did_not_build_is_refused_not_wiped() -> None:
    """The seed DETACH-DELETEs every `:Point`, so a foreign target must be refused.

    Two refusals (both raising, which `main` turns into exit 2 — `could not run`, never
    `drift`): a node label the harness never writes, and a Point id it never wrote. Its
    own corpus graph plus its own bench padding is the one shape it accepts.
    """
    with pytest.raises(RuntimeError, match="Operator"):
        harness._refuse_a_foreign_graph(_FakeGraph({"Point", "Operator"}, []), "real-graph")
    with pytest.raises(RuntimeError, match="never wrote"):
        harness._refuse_a_foreign_graph(
            _FakeGraph({"Point"}, ["a-real-point-id"]), "real-graph")
    harness._refuse_a_foreign_graph(
        _FakeGraph({"Point"}, [row["id"] for row in harness.CORPUS] + ["p-pad-00001"]),
        "cypher-diff",
    )


@pytest.mark.parametrize("knob", [None, "none", "0"],
                         ids=["unset", "opt-out-none", "opt-out-zero"])
def test_the_seed_refuses_a_foreign_graph_before_it_deletes(monkeypatch, knob) -> None:
    """The guard is WIRED into `seed_graph`, not merely available.

    ⛔ Calling `_refuse_a_foreign_graph` directly (the test above) stays green if the call
    site is deleted — measured: replacing it with `pass` survived. This drives
    `seed_graph` through a stand-in `falkordb`, so a missing call REDDENS before any
    `DETACH DELETE` could run.

    ⛔ The stand-in asserts the read BOUND was PASSED, not the value it resolved to
    (`#13212`): `_bounded_server_socket_kwargs()` answers `socket_timeout=None` for every
    spelling of the DOCUMENTED opt-out, so asserting a non-None value reddened this row on
    a tree that obeyed #3065. The two documented shapes are asserted at the end so the pin
    cannot accuse correct code.
    """
    # The operator's own shell must not decide this row's verdict.
    monkeypatch.delenv("TORTOISE_DB_SOCKET_TIMEOUT", raising=False)
    monkeypatch.delenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", raising=False)
    if knob is not None:
        monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", knob)

    client = SimpleNamespace(select_graph=lambda name: _FakeGraph({"Point", "Operator"}, []))
    seen: dict = {}

    def _from_url(url, **kwargs):
        seen.update(kwargs)
        return client

    monkeypatch.setitem(
        sys.modules, "falkordb", SimpleNamespace(FalkorDB=SimpleNamespace(from_url=_from_url)))
    with pytest.raises(RuntimeError, match="Operator"):
        harness.seed_graph("docker://:p@127.0.0.1:1", "real-graph")
    assert "socket_timeout" in seen, (
        "the seed's client was constructed with NO read bound (#3065/#8118): "
        f"from_url received {sorted(seen)}")
    if knob is None:
        assert seen["socket_timeout"] > 0, (
            f"the seed's client received `socket_timeout=None` with no opt-out exported: {seen}")
    else:
        assert seen["socket_timeout"] is None, (
            f"TORTOISE_DB_SOCKET_TIMEOUT={knob} is the documented unbounded opt-out and the "
            f"resolver's answer must reach the seed too: {seen}")


@pytest.mark.parametrize("axis", [None, "--graph-uri", "--record-dsn"],
                         ids=["both-omitted", "graph-uri", "record-dsn"])
def test_the_store_targets_are_named_never_inherited_from_the_environment(
    monkeypatch, axis
) -> None:
    """No ambient `TORTOISE_DB_URI` / `TORTOISE_RECORD_DSN` default — PER AXIS.

    Both targets defaulted to the PRODUCT's own stores while the seed deletes the target
    graph's `:Point` rows and rewrites its tenant's `public.point` rows, so a bare
    invocation in a developer shell could wipe the store that shell pointed at.

    ⛔ Why parametrised: the guard is `if not graph_uri or not record_dsn`, so with BOTH
    omitted it fires on whichever axis is still empty — a regression restoring the OTHER
    axis from the environment is then invisible (measured). Each axis is therefore tested
    with the other target supplied EXPLICITLY. The seeds are stubbed to FAIL loudly,
    because an exit-code-only assertion cannot tell a refusal from an unreachable lane.
    """
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@127.0.0.1:6379")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://postgres:x@127.0.0.1:5432/db")
    monkeypatch.setattr(
        harness, "seed_graph",
        lambda *_a, **_k: pytest.fail("must not seed from an ambient target"))
    monkeypatch.setattr(
        harness, "seed_record",
        lambda *_a, **_k: pytest.fail("must not seed from an ambient target"))
    other = {
        "--graph-uri": ["--record-dsn", "postgresql://u:p@127.0.0.1:5432/db"],
        "--record-dsn": ["--graph-uri", "docker://:p@127.0.0.1:1"],
    }.get(axis, [])
    assert harness.main(["--candidate", "point-by-id", *other]) == 2, (
        "a store target inherited from the environment must refuse (2 = could not run) "
        "before either seed touches a store")


def test_a_credential_never_reaches_the_output() -> None:
    """The secret-hygiene rule the record modules apply, applied here too."""
    redacted = harness._redact("postgresql://postgres:s3cret@127.0.0.1:15499/db")
    assert "s3cret" not in redacted
    assert "postgres:***@" in redacted


def test_a_password_containing_an_at_sign_is_redacted_whole() -> None:
    """`@` is legal unencoded in a password, and the authority ends at the LAST one.

    The pre-fix `_redact` split on the FIRST `@`, so
    `postgresql://postgres:p@ssw0rd@host/db` printed `ssw0rd` — the tail of a working
    credential, in CI logs, on every run. libpq and redis-py both split userinfo at the
    last `@`, so this is reachable with a real generated DSN.
    """
    leaked = harness._redact("postgresql://postgres:p@ssw0rd@127.0.0.1:15499/db")
    assert "ssw0rd" not in leaked, f"the password tail reached the output: {leaked}"
    assert "p@ssw0rd" not in leaked
    assert leaked == "postgresql://postgres:***@127.0.0.1:15499/db"


# --------------------------------------------------------------------------- #
# THE EXIT-CODE CONTRACT — a false PASS class.
# --------------------------------------------------------------------------- #


def _stubbed_agreement(monkeypatch):
    """Stub the stores and the two query legs so `main()` never touches a real backend."""
    monkeypatch.setattr(
        harness, "seed_graph", lambda *_a, **_k: {"graph": "g", "points": 6})
    monkeypatch.setattr(harness, "seed_record", lambda *_a, **_k: {"points": 6})
    ids = [("p-null-content",), ("p-retired",), ("p-null-created",)]
    monkeypatch.setattr(harness, "run_cypher", lambda *_a, **_k: (ids, ["id"]))
    monkeypatch.setattr(harness, "run_sql", lambda *_a, **_k: (ids, ["id"]))


def test_an_unexpected_failure_is_could_not_run_not_a_difference(monkeypatch, capsys) -> None:
    """Exit **1** means "the diff is NON-EMPTY", so a crash must not be able to reach it.

    `bench()` used to be called outside every inner `try` and `main()` had no outer
    boundary, so any exception there escaped as the interpreter's own exit 1 — this
    tool's word for a FINDING — and `cypher-diff.yml`'s mismatch step passes only on
    `rc == 1`, because 1 is the evidence the harness CAN fail. So a crash satisfied the
    assertion the job exists for. Arm (a) is the real reproducer, not a synthetic raise:
    `--bench 10 --bench-iters 0` reaches `statistics.median([])` inside `bench()`.
    """
    import statistics

    _stubbed_agreement(monkeypatch)
    argv = ["--graph-uri", "docker://:p@127.0.0.1:1",
            "--record-dsn", "postgresql://u:p@127.0.0.1/db"]
    bench_argv = [*argv, "--bench", "10", "--bench-iters", "0"]

    # (a) the real defect: median([]) inside bench() — must be 2, never 1
    monkeypatch.setattr(harness, "bench", lambda *_a, **_k: statistics.median([]))
    assert harness.main([*bench_argv, "--candidate", "point-listing"]) == 2
    err = capsys.readouterr().err
    assert "could not run" in err, err
    assert "StatisticsError" in err, err
    assert 2 != 1, "the whole finding: a crash must not share the code that means 'different'"

    # (b) the boundary is not exception-type-specific
    def boom(*_a, **_k):
        raise RuntimeError("the driver changed its mind")

    monkeypatch.setattr(harness, "bench", boom)
    assert harness.main([*bench_argv, "--candidate", "point-listing"]) == 2
    assert "RuntimeError" in capsys.readouterr().err

    # (c) …and it does NOT absorb a verdict: a real difference is still 1
    monkeypatch.setattr(harness, "diff", lambda *_a, **_k: {
        "equal": False, "differences": [{"kind": "row-count"}],
        "columns": {"cypher": ["id"], "sql": ["id"]}, "fingerprint": "f"})
    assert harness.main([*argv, "--candidate", "point-listing", "--json"]) == 1


def test_a_listing_is_not_a_verdict(capsys) -> None:
    """`--list` prints candidates and compares nothing, so it is not exit 0 either."""
    assert harness.main(["--list"]) == harness.EXIT_NO_VERDICT
    assert harness.EXIT_NO_VERDICT != 0


def test_the_benchmark_reports_no_verdict_and_still_checks_the_corpus(monkeypatch) -> None:
    """`--bench` is a MEASUREMENT: it must not exit 0, and it must still refuse a corpus
    that lacks a declared edge.

    Exit 0 is this tool's word for "the two forms are the same answer". `--bench` diffed
    nothing and used to return 0 — before the corpus-edge check too — so a caller keying
    on 0 read a timing run as agreement.
    """
    _stubbed_agreement(monkeypatch)
    monkeypatch.setattr(harness, "bench", lambda *_a, **_k: {"candidate": "point-listing"})
    argv = ["--graph-uri", "docker://:p@127.0.0.1:1",
            "--record-dsn", "postgresql://u:p@127.0.0.1/db",
            "--bench", "10"]

    # (a) the corpus edge is present -> the bench runs, and it does NOT report equal
    assert harness.main([*argv, "--candidate", "point-listing"]) == harness.EXIT_NO_VERDICT
    assert harness.EXIT_NO_VERDICT != 0

    # (b) the corpus edge is ABSENT -> refused with 2, and `bench` never ran
    monkeypatch.setattr(harness, "run_cypher", lambda *_a, **_k: ([], ["id"]))
    monkeypatch.setattr(harness, "run_sql", lambda *_a, **_k: ([], ["id"]))
    ran = []
    monkeypatch.setattr(harness, "bench", lambda *_a, **_k: ran.append(1) or {})
    assert harness.main([*argv, "--candidate", "point-listing"]) == 2
    assert ran == [], "a corpus missing a declared edge must be refused BEFORE it is measured"
