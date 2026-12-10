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
3. **A DSN must never reach stdout.** `_redact` split on the FIRST `@`, so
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
