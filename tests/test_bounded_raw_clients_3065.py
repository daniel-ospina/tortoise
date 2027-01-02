"""#3065 — every product FalkorDB client carries a BOUNDED socket read.

Follow-up to #2969. ``falkordb.FalkorDB.__init__`` defaults
``socket_timeout=None`` and passes it to ``redis.Redis`` explicitly, which
OVERRIDES redis-py's own ``DEFAULT_SOCKET_TIMEOUT`` — so a raw client built
without the kwarg is not "5s by default", it is **unbounded**. A server-side
stall (the #2969 active-defrag loop, #2838's MERGE lock) then parks the caller
in ``recv()`` forever: the process is alive, 0% CPU, no error and no log. The
raw clients in the package that carried no bound (``session_indexer``'s
graph-entity lookup) or knob-blind literals (``backup``'s BGSAVE, the ``doctor``
probe) each re-derived their own socket policy, so ``TORTOISE_DB_SOCKET_TIMEOUT``
/ ``TORTOISE_DB_SOCKET_CONNECT_TIMEOUT`` reached the projection's client only.

This file pins the remedy: ONE resolution point
(``projection._bounded_server_socket_kwargs``), every product construction site
routed through it, and — the systemic half — an AST guard so the NEXT raw client
cannot be added without a read bound.

#8118 extends that guard over the TOOL surfaces (``tools/``, ``graph-scripts/``,
``apps/``), where the identical defect survived because #3065's scan scope was
deliberately the product package: nine more unbounded constructions, and four of
them were not named in the issue body until the tree was re-measured. The scan
roots are PINNED, so widening the guard is a visible edit rather than a quiet
side effect.

Tests:
  1. Resolver semantics (bounded default, per-lane knobs, the explicit
     ``none`` opt-out preserved).
  2. Wiring: the indexer, BGSAVE and doctor-probe clients actually RECEIVE the
     bound, and follow the knobs.
  3. The bound is real: a resolved read timeout interrupts a silent peer's
     stalled read, and an ABSENT one parks the caller (the #2969 shape).
  4. The AST guard + its anti-vacuity inventory.

Measured before the fix (pinned by hand, on the pinned falkordb build):
``session_indexer``'s client had ``socket_timeout=None`` AND
``socket_connect_timeout=None``; the resolved policy is ``10.0`` / ``2.0``.
"""

from __future__ import annotations

import ast
import contextlib
import socket
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PRODUCT_PKG = REPO_ROOT / "tortoise"

# The construction sites in the product package, pinned explicitly. A NEW site
# reds this guard twice over: its file is absent from the map, or its count
# differs from the pinned number. That is the point — an inventory that can
# drift silently is an inventory that has already drifted (#1349/#3616 class).
_EXPECTED_SITES = {
    "tortoise/__main__.py": 1,           # the doctor graph probe
    "tortoise/backup.py": 1,             # BGSAVE
    "tortoise/projection/__init__.py": 2,  # embedded + server branches
    "tortoise/session_indexer.py": 1,    # graph-entity keyword lookup
    "tortoise/acl_graph_users.py": 1,    # the ACL admin client
    "tortoise/hosted_backup.py": 1,      # the restore-swap copy client
    # #17427: the out-of-band capacity tripwire's FalkorDB INFO memory read;
    # spreads `_bounded_server_socket_kwargs()` (TORTOISE_DB_SOCKET_TIMEOUT).
    "tortoise/capacity_watch.py": 1,
}

#: Sites whose read bound lives OUTSIDE the constructor call, each pinned to the
#: test that FAILS if the bound is removed. An entry here is a CLAIM, not a
#: waiver: #3065's defect was an unbounded ``recv()``, so a site may only be
#: listed alongside something that proves its bound exists. The inventory above
#: still pins these files, so a SECOND client in one of them reds on the count.
_BOUND_LIVES_ELSEWHERE = {
    # ``redis.Redis(connection_pool=ConnectionPool(**kwargs))``, built with
    # ``kwargs["socket_timeout"] = _restore_swap_timeout_s()`` (#3813) and NO
    # retry. The bound belongs to the POOL, so the call node cannot show it.
    "tortoise/hosted_backup.py":
        "tests/test_7357_transport_legibility.py::test_the_restore_swap_client_carries_the_note",
    # #8118: the viz server's boot client is ``FalkorDB(**kwargs)`` where
    # ``kwargs`` comes from ``apps/graph-viz/server/connection.py::
    # build_connection_kwargs()`` — a pure env→kwargs builder with its own unit
    # test, deliberately bounded THERE (the builder is the seam a test can
    # observe without booting a connection). The proving test lives in this
    # file so an exemption can never point at the very builder it is excusing.
    "apps/graph-viz/server/main.py":
        "tests/test_bounded_raw_clients_3065.py"
        "::test_the_graph_viz_kwargs_builder_carries_the_bounded_read",
}


# ═══════════════════════════════════════════════════════════════════════════
# 1. The one resolution point
# ═══════════════════════════════════════════════════════════════════════════

#: The resolver's name, as a constant because the scan RESOLVES a spread's local
#: back to this call and a second spelling would silently stop grading it.
_BOUNDED_RESOLVER = "_bounded_server_socket_kwargs"

#: The ONE module where a `def _bounded_server_socket_kwargs` IS the resolver rather
#: than a shadow of it. Everywhere else the name must arrive by IMPORT.
_RESOLVER_HOME = "tortoise/projection/__init__.py"

#: The MODULE the resolver is defined in — the only import source that
#: binds its name to its definition. An import from anywhere else is a
#: shadow with an import statement in front of it (#10893 cycle 5).
_RESOLVER_HOME_MODULE = "tortoise.projection"

def _socket_pair(kwargs: dict) -> dict:
    """The resolver's SOCKET half, so the pinned pairs below stay about the
    bound while the retry policy is pinned separately (#2969)."""
    return {k: v for k, v in kwargs.items() if k != "retry"}


def test_the_resolver_defaults_to_a_bounded_read_and_connect():
    """Both keys must be PRESENT and positive.

    ``falkordb`` defaults ``socket_timeout=None`` and hands it to redis-py
    explicitly, so an ABSENT key is the unbounded bug — this asserts the key
    exists and is a positive number, not merely "not None by accident".
    """
    from tortoise.projection import (
        _DB_CONNECT_TIMEOUT_DEFAULT,
        _DB_SOCKET_TIMEOUT_DEFAULT,
        _bounded_server_socket_kwargs,
    )

    kwargs = _bounded_server_socket_kwargs()
    assert _socket_pair(kwargs) == {
        "socket_connect_timeout": _DB_CONNECT_TIMEOUT_DEFAULT,
        "socket_timeout": _DB_SOCKET_TIMEOUT_DEFAULT,
    }
    assert kwargs["socket_timeout"] > 0, "an absent/None read bound IS the #3065 hang"
    assert kwargs["socket_connect_timeout"] > 0
    # #2850's budget rule, restated here because a raw client is where it is
    # easiest to lose: the connect bound must beat a 5s health-check budget.
    assert kwargs["socket_connect_timeout"] < 5.0


def test_the_resolver_follows_the_per_lane_knobs(monkeypatch):
    """The #2969 knobs are the reason the resolver exists — they must WIN."""
    from tortoise.projection import _bounded_server_socket_kwargs

    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "3")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "0.5")

    assert _socket_pair(_bounded_server_socket_kwargs()) == {
        "socket_connect_timeout": 0.5,
        "socket_timeout": 3.0,
    }


def test_the_resolver_keeps_the_explicit_unbounded_opt_out(monkeypatch):
    """``none`` is the DOCUMENTED escape hatch — unifying the sites must not
    quietly turn an operator's explicit opt-out into a bound, nor a bound into
    an opt-out."""
    from tortoise.projection import _bounded_server_socket_kwargs

    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "none")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "off")

    assert _socket_pair(_bounded_server_socket_kwargs()) == {
        "socket_connect_timeout": None,
        "socket_timeout": None,
    }
    # #2969: the retry policy is INDEPENDENT of the bound's opt-out. Disabling
    # the bound must not also change the multiplier, or the two knobs would
    # interact in a way no call site can see. ZERO retries is the policy: the
    # bound is the wait (``_no_server_retry``), whether or not it is set.
    assert _bounded_server_socket_kwargs()["retry"]._retries == 0


# ═══════════════════════════════════════════════════════════════════════════
# 2. Wiring — the bound reaches each product client
# ═══════════════════════════════════════════════════════════════════════════

def _recording_falkordb(captured: list[dict], error: Exception | None = None):
    """A ``falkordb.FalkorDB`` stand-in recording its ctor kwargs.

    Returns a CLASS (not a Mock) so ``cypher_guard`` takes its real subclassing
    path and the kwargs recorded are the ones the vendor constructor receives.
    """

    class _Result:
        result_set = (("SiblingParser",), ("UnrelatedThing",))

    class _Graph:
        def query(self, cypher, *args, **kwargs):
            if error is not None:
                raise error
            return _Result()

    class _Connection:
        """The vendor client's command channel (``.connection``)."""

        def __init__(self, commands: list):
            self.commands = commands

        def execute_command(self, *args, **kwargs):
            self.commands.append(args[0])

    class _Recorder:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.commands: list = []
            self.connection = _Connection(self.commands)
            captured.append(kwargs)

        def select_graph(self, name):
            return _Graph()

    return _Recorder


def _indexer_kwargs(monkeypatch) -> dict:
    """Run one real ``_graph_entity_keywords`` pass; return the client kwargs."""
    import falkordb

    from tortoise import session_indexer as si

    captured: list[dict] = []
    # The client is a process-wide cache — without this reset the previous
    # test's handle is reused and nothing is constructed (a vacuous pass).
    monkeypatch.setattr(si, "_graph_db", None)
    monkeypatch.setattr(si, "_graph_warned", False)
    monkeypatch.setattr(falkordb, "FalkorDB", _recording_falkordb(captured))
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@db.example.com:6379/tortoise")

    assert si._graph_entity_keywords("SiblingParser is discussed here") == [
        "SiblingParser"]
    assert len(captured) == 1, "exactly one client must be constructed"
    return captured[0]


def test_session_indexer_client_carries_the_bounded_read(monkeypatch):
    """#3065: this site passed NO bound — ``socket_timeout=None`` on the wire."""
    kwargs = _indexer_kwargs(monkeypatch)

    assert kwargs["socket_timeout"] is not None, (
        "an absent read bound is the unbounded recv() #3065 exists to kill")
    assert kwargs["socket_timeout"] > 0
    assert kwargs["socket_connect_timeout"] is not None
    assert kwargs["socket_connect_timeout"] > 0


def test_session_indexer_client_follows_the_knobs(monkeypatch):
    """The point of the shared resolver: the product knob reaches THIS client."""
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "3")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "0.5")

    kwargs = _indexer_kwargs(monkeypatch)

    assert kwargs["socket_timeout"] == 3.0
    assert kwargs["socket_connect_timeout"] == 0.5


def _bgsave_client_kwargs(monkeypatch, captured: list[dict]) -> dict:
    from tortoise.backup import _bgsave

    monkeypatch.setattr("falkordb.FalkorDB", _recording_falkordb(captured))

    assert _bgsave("docker://:pw@snapshot.example.com:6379/tortoise") == "ok"
    assert len(captured) == 1
    return captured[0]


def test_bgsave_client_carries_the_bounded_read(monkeypatch):
    """#3065: this site's 5s/10s literals were knob-BLIND, not absent.

    Bounded already — so this test is about the SECOND half of the defect: an
    operator's ``TORTOISE_DB_SOCKET_TIMEOUT`` has to reach the snapshot path
    too, or the product has one knob per client.
    """
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "7")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "1")

    captured: list[dict] = []
    kwargs = _bgsave_client_kwargs(monkeypatch, captured)

    assert kwargs["socket_timeout"] == 7.0, "the knob must reach BGSAVE"
    assert kwargs["socket_connect_timeout"] == 1.0


def test_bgsave_still_dials_the_uri_and_still_issues_the_bgsave(monkeypatch):
    """The recorder is exercised for real, so the kwargs assertions above
    cannot pass against a client the BGSAVE path never actually used.
    """
    captured: list[dict] = []
    _bgsave_client_kwargs(monkeypatch, captured)

    assert captured[0]["host"] == "snapshot.example.com"
    assert captured[0]["port"] == 6379


def test_doctor_probe_client_carries_the_bounded_read(monkeypatch, capsys):
    """#3065: the probe's literals were knob-blind too.

    ``doctor`` is the tool an operator reaches for WHEN the graph is wedged, so
    it is the worst place to park on a bound nobody configured.
    """
    import argparse

    from tortoise.__main__ import _cmd_doctor

    captured: list[dict] = []
    monkeypatch.setattr("falkordb.FalkorDB", _recording_falkordb(captured))
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "4")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "1")

    _cmd_doctor(argparse.Namespace(
        cmd="doctor", db="docker://:pw@probe.example.com:6379/tortoise",
        path=None, offline=True))
    capsys.readouterr()

    assert captured, "the doctor graph probe must construct a client"
    assert captured[0]["socket_timeout"] == 4.0
    assert captured[0]["socket_connect_timeout"] == 1.0


# ═══════════════════════════════════════════════════════════════════════════
# 3. The bound is REAL — it interrupts a stalled read
# ═══════════════════════════════════════════════════════════════════════════

def _silent_peer() -> tuple[socket.socket, list, int]:
    """A listening socket that accepts and then says nothing (#2969's shape)."""
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    held: list = []

    def accept_and_say_nothing():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            held.append(conn)   # kept open, never written to

    threading.Thread(target=accept_and_say_nothing, daemon=True).start()
    return server, held, server.getsockname()[1]


def test_the_resolved_read_bound_interrupts_a_stalled_read(monkeypatch):
    """The end-to-end proof, on a real socket: with the resolved bound the read
    raises ``TimeoutError`` AT the bound; without one it never returns.

    This is the measurement #3065's evidence rests on — a client that is only
    *configured* with a bound proves nothing until a silent peer is timed
    against it.
    """
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "1")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "2")
    from tortoise.projection import _bounded_server_socket_kwargs

    server, held, port = _silent_peer()
    try:
        # The resolver already pins `Retry(NoBackoff(), 0)` (#2969), which IS
        # the policy this test wants: ZERO retries, so the caller waits exactly
        # one `socket_timeout` and this stays a measurement of the SOCKET BOUND
        # rather than of a multiplier. `retry` is popped from the spread and
        # passed explicitly ONCE — not to override a policy, but because
        # spreading the dict AND passing `retry=` would raise `TypeError: got
        # multiple values for keyword argument 'retry'`. Passing it explicitly
        # keeps the subject bound-only: if the resolver's retry policy ever
        # changes, this test still measures one bound.
        kwargs = {k: v for k, v in _bounded_server_socket_kwargs().items()
                  if k != "retry"}
        client = redis.Redis(host="127.0.0.1", port=port,
                             retry=Retry(NoBackoff(), 0),
                             **kwargs)
        started = time.monotonic()
        with pytest.raises(redis.exceptions.TimeoutError):
            client.execute_command("PING")
        elapsed = time.monotonic() - started
        # Both ends: a fast-fail would be << the bound (something other than
        # the read timed out), and a hang would exceed it.
        assert 0.5 <= elapsed < 3.0, f"bound not consumed as a bound: {elapsed:.2f}s"
    finally:
        for conn in held:
            conn.close()
        server.close()


def test_an_absent_read_bound_parks_the_caller_in_recv():
    """The falsification half: ``socket_timeout=None`` — what the indexer passed
    before this fix — does NOT return, which is why the defect was invisible.

    Bounded to a 0.6s observation so the test itself cannot hang; the peer can
    never answer, so "still running" is the only possible outcome.
    """
    import redis

    server, held, port = _silent_peer()
    try:
        client = redis.Redis(host="127.0.0.1", port=port,
                             socket_timeout=None, socket_connect_timeout=2)
        done = threading.Event()

        def _read_forever():
            # The read is EXPECTED never to return; whatever the eventual
            # cleanup raises (the peer closing) is not the assertion's subject.
            with contextlib.suppress(Exception):
                client.execute_command("PING")
            done.set()

        threading.Thread(target=_read_forever, daemon=True).start()
        assert not done.wait(0.6), (
            "an unbounded read returned against a silent peer — the harness "
            "cannot distinguish bounded from unbounded")
    finally:
        for conn in held:
            conn.close()
        server.close()


# ═══════════════════════════════════════════════════════════════════════════
# 4. The systemic half — no product client may skip the bound
# ═══════════════════════════════════════════════════════════════════════════

#: The ONE declaration of which callables are client constructions. The #3065
#: read-bound scan and the #6882 guard-seam scan both derive from it, so a name
#: added for one verdict cannot drift out of the other.
_GUARD_SEAM = "guarded_client"
_FALKORDB_CLIENT_NAMES = frozenset({"FalkorDB", _GUARD_SEAM})

#: Class/function names that reach the socket. Kept in one place so the
#: predicate, the alias scan and the negative controls cannot drift apart.
_CLIENT_NAMES = _FALKORDB_CLIENT_NAMES | {"Redis", "StrictRedis", "from_url"}

#: Modules whose ``from … import Redis as R`` makes a construction take a name
#: the predicate would otherwise never see. ``tortoise`` is included because it is
#: the real home of the guard seam (``from tortoise.cypher_guard import
#: guarded_client as G``) — without it that alias is unresolvable and the control
#: for it passes vacuously.
_CLIENT_MODULES = {"redis", "falkordb", "tortoise"}


#: The production constructors that MUST route through the #3595 guard seam
#: (#6882). Pinned explicitly: a new guarded site, or a revert to a raw
#: ``FalkorDB(...)``, changes this map or adds an offender.
_EXPECTED_GUARD_SEAM_SITES = {
    "tortoise/__main__.py": 1,             # the doctor graph probe
    "tortoise/backup.py": 1,               # BGSAVE
    "tortoise/projection/__init__.py": 2,  # embedded + server branches
    "tortoise/session_indexer.py": 1,      # graph-entity keyword lookup
    # #7357: the two bare ``redis.Redis`` clients the SCOPE paragraph used to
    # name as exceptions — the restore-swap copy client (its #3813 pool/second
    # read bound is unchanged; only the CONSTRUCTION goes through the seam) and
    # the ACL admin client. They are here because the seam is what carries the
    # operator guard and the instance-outage note, not because of FalkorDB
    # handles they never yield.
    "tortoise/hosted_backup.py": 1,        # the restore-swap copy client
    "tortoise/acl_graph_users.py": 1,      # the ACL admin client
}


def _client_aliases(tree: ast.AST) -> dict[str, str]:
    """Local name → the client name it aliases through an ``as`` import.

    A name-based predicate is blind to ``from redis import Redis as R`` — so
    ``R(host=…)`` reached the socket and matched nothing, neither offender nor
    inventory. MEASURED on this branch. The alias map is collected per module
    and threaded into the predicate so an import cannot hide a client.

    A MAP, not a set: the guard-seam verdict (#6882) must know WHICH name an
    alias resolves to (``guarded_client`` or a raw ``FalkorDB``), and a bare set
    cannot answer that.
    """
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if (node.module or "").split(".")[0] not in _CLIENT_MODULES:
            continue
        for a in node.names:
            if a.name in _CLIENT_NAMES and a.asname:
                aliases[a.asname] = a.name
    return aliases


def _client_verb(node: ast.Call, aliases: dict[str, str] | None = None) -> str | None:
    """The recognised client name *node* constructs, else ``None``.

    The ONE predicate behind both systemic guards: it resolves attribute forms
    (``falkordb.FalkorDB``), plain names, and ``as`` aliases, so
    :func:`_constructs_a_client` (has a read bound) and the guard-seam scan
    (#6882: did NOT skip the guard seam) can never disagree about what counts as
    a construction.
    """
    func = node.func
    if isinstance(func, ast.Name):
        if aliases and func.id in aliases:
            return aliases[func.id]
        return func.id if func.id in _CLIENT_NAMES else None
    if isinstance(func, ast.Attribute):
        return func.attr if func.attr in _CLIENT_NAMES else None
    return None


def _constructs_a_client(node: ast.Call, aliases: dict[str, str] | None = None) -> bool:
    """True for a raw client construction, whatever its class is called.

    Three class shapes reach the same socket: the falkordb wrapper
    (``FalkorDB(...)``), the package's guard seam (``guarded_client(...)``),
    and a BARE redis client (``redis.Redis(...)`` / ``redis.StrictRedis(...)``
    / ``redis.from_url(...)``) — plus an ``as``-aliased import of any of them.
    Recognising only the first two is a blind spot that was MEASURED, not
    assumed: a bare unbounded ``redis.Redis`` added to ``tortoise/`` left this
    guard green, because no predicate matched it and the inventory therefore
    never changed (#3065 follow-up).

    COVERAGE, stated so this guard does not over-claim: it recognises those
    call shapes and aliases. A construction reached through indirection this
    scan cannot follow — a factory that returns a client, a name bound at
    runtime — is NOT counted, and is what the `_EXPECTED_SITES` inventory's
    explicit-edit requirement is there to make someone look at.
    """
    return _client_verb(node, aliases) is not None


def _is_the_resolver_call(node: ast.AST) -> bool:
    """Is ``node`` EXACTLY a no-argument call to the shared bounds resolver?

    ⛔ EXACT SHAPE, NOT A SUBSTRING. The first cut of this predicate matched the
    resolver's NAME anywhere in the call's unparsed text, so
    ``dict(_bounded_server_socket_kwargs(), socket_timeout=None)`` passed — the
    forbidden unbounded value, accepted because the resolver's name appeared
    somewhere inside the expression. The shape is graded here instead: the
    callee IS the resolver, and it takes nothing, so there is nothing to wrap.
    """
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == _BOUNDED_RESOLVER
        and not node.args
        and not node.keywords
    )


#: The ONE read-only consumer the resolution is allowed to hand the bounds to.
#: `shared_server_client` derives its cache key from the SAME dict it spreads, so
#: the key call is a legitimate second mention; anything else that takes the name
#: as an argument could mutate it, so it is refused.
_READ_ONLY_BOUNDS_CONSUMERS = {"_shared_server_client_key"}


def _target_binds(target: ast.AST | None, name: str) -> bool:
    """Does this assignment target bind ``name`` (including through a tuple/star) ?"""
    if target is None:
        return False
    if isinstance(target, ast.Name):
        return target.id == name
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_target_binds(elt, name) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _target_binds(target.value, name)
    return False


def _binds_through_an_import(tree: ast.AST, name: str) -> bool:
    """Does an import in ``tree`` bind ``name``?

    ⛔ AN IMPORT ALIAS EMITS NO `ast.Name` (review cycle 5, MEASURED). `import a as socket_kwargs`
    and `from mod import EMPTY as socket_kwargs` bind through `ast.alias`, so the "exactly ONE
    store" census — which walks `ast.Name` nodes — counted one store and the aliased `{}` reached
    the constructor. `import a.b` binds the ROOT name (`a`), which is why the first component is
    what is compared.

    A `from x import *` binds no specific name, so it is not this arm's business; the resolver's
    own binding is graded by its SOURCE module in ``_binds_without_an_import``, and a spread's
    name would have to be spelled by the star import to matter.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
                (alias.asname or alias.name.split(".")[0]) == name
                for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and any(
                (alias.asname or alias.name) == name for alias in node.names):
            return True
    return False


def _is_the_single_def(tree: ast.AST, name: str) -> bool:
    """Is ``name`` bound in ``tree`` by EXACTLY ONE `def`, and nothing else?

    The home module is exempt from the shadow checks because the resolver's own
    `def` lives there. That exemption must not extend to a SECOND binding of the
    same name — a duplicate `def`, a lambda, an import alias or a pattern capture
    would all shadow it inside the one file the exemption covers.
    """
    defs = [node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name]
    if len(defs) != 1:
        return False
    # ⛔ A DECORATED `def` DOES NOT BIND THE FUNCTION (review delta, MEASURED): the decorator runs
    # and the name receives ITS RETURN VALUE, so the "exactly one def, and nothing else" contract is
    # already false — a `@_wrap` returning `{}` puts a second `{}` behind the resolver's name inside
    # the one module the exemption covers, and the scan certified BOUNDED. Measured True before this
    # arm; every other second-binding family here was already refused.
    if defs[0].decorator_list:
        return False
    if _binds_through_an_import(tree, name) or _binds_through_a_pattern(tree, name):
        return False
    # ⛔ A STAR IMPORT BINDS WITH NO NODE TO GRADE (review cycle 10, MEASURED): it was
    # the ONE family that survived the home-module exemption while every other binder
    # was refused, so a `from x import *` in the home module could put a second `{}`
    # behind the resolver's name and `_is_the_single_def` still returned True. The
    # sibling check refuses it for every other module; this one must too. A PEP-695
    # `type X = dict` alias is the same class of second binding.
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            return False
        if (isinstance(node, ast.TypeAlias)
                and getattr(node.name, "id", None) == name):
            return False
    for node in ast.walk(tree):
        # an ASSIGNMENT alias (`x = lambda: {}`, `x = partial(...)`) binds the name to
        # something that is not the `def` the exemption is for
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = (node.targets if isinstance(node, ast.Assign) else [node.target])
            if any(_target_binds(target, name) for target in targets):
                return False
        # a PARAMETER of that name (a nested `def` or a lambda) is another binding
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
            if any(param.arg == name for param in params):
                return False
            if (args.vararg is not None and args.vararg.arg == name) or \
                    (args.kwarg is not None and args.kwarg.arg == name):
                return False
        elif (isinstance(node, ast.ClassDef) and node.name == name) or (isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension,
                              ast.NamedExpr)) and _target_binds(node.target, name)):
            return False
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            if any(_target_binds(item.optional_vars, name)
                   for item in node.items if item.optional_vars is not None):
                return False
        elif isinstance(node, ast.ExceptHandler) and node.name == name:
            return False
    return True


def _binds_through_a_pattern(tree: ast.AST, name: str) -> bool:
    """Does a `match` pattern in ``tree`` bind ``name``?

    ⛔ PATTERN BINDINGS ARE INVISIBLE TO A `Name` WALK (review cycle 4, MEASURED).
    ``case {"b": socket_kwargs}``, ``case [*socket_kwargs]`` and ``case {**socket_kwargs}`` bind
    through ``ast.MatchAs`` / ``ast.MatchStar`` / ``ast.MatchMapping.rest``, none of which is an
    ``ast.Name`` — so the "exactly ONE store" rule counts one store, the pattern's own ``{}``
    reaches the constructor, and the scan reports BOUNDED. Measured through the live scan path
    before this arm existed:

        socket_kwargs = _bounded_server_socket_kwargs()
        match {"b": {}}:
            case {"b": socket_kwargs}: pass          # a second binding, invisible
        guarded_client(F, host='h', **socket_kwargs)   # scan said BOUNDED

    It is the same call family as the ``for`` / ``with`` / ``except`` targets the store rule
    already covers, and it is refused the same way: the name is bound somewhere other than the
    one resolver assignment.
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name:
            return True
        if isinstance(node, ast.MatchMapping) and node.rest == name:
            return True
    return False


def _binds_without_an_import(tree: ast.AST, name: str) -> bool:
    """Does ``tree`` bind ``name`` to anything that is NOT an import?

    ⛔ THE NAME IS NOT THE SYMBOL (#10893 review cycle 3, MEASURED).
    ``_is_the_resolver_call`` matches the CALL by identifier, so a shadow of the
    name certifies whatever the shadow returns, and the construction site is
    then reported BOUNDED with no read bound at all — the exact #3065 fail-open,
    where ``recv()`` parks forever on a stalled server:

        def _bounded_server_socket_kwargs(): return {}      # module-level shadow
        def f():
            socket_kwargs = _bounded_server_socket_kwargs()
            guarded_client(F, host='h', **socket_kwargs)    # scan said BOUNDED

    The same bypass works with the spread of the CALL rather than a local, and
    with ``_bounded_server_socket_kwargs = lambda: {}`` — so the BINDING SITE
    FAMILY is graded, not one spelling of it.

    The legitimate binding at every production call site is an IMPORT
    (``from tortoise.projection import _bounded_server_socket_kwargs``, spelled
    function-locally), so an import is allowed and every other binding site
    refuses: ``def``/``class``, assignment, annotation, aug-assign, walrus,
    ``for``/``with``/``except`` target, and a parameter. The resolver's own
    module is the one place a ``def`` of that name IS the resolver, and the
    scans exclude it by path.

    ⛔ THE SAME RULE APPLIES TO THE PERMITTED CONSUMERS (review cycle 4, MEASURED).
    ``_READ_ONLY_BOUNDS_CONSUMERS`` was resolved by bare IDENTIFIER, so a
    module-local ``def _shared_server_client_key(d): d.pop('socket_timeout', None)``
    was accepted as the read-only consumer and the constructor then received the
    stripped dict — "the name is not the symbol", the identical asymmetry one
    name over. The caller passes an EMPTY consumer set when a consumer's name is
    shadowed, so a shadowed consumer is simply not trusted.

    ⛔ TWO BINDING FAMILIES PRODUCE NO ``ast.Name`` AND WERE INVISIBLE HERE
    (review cycle 6, MEASURED). ``_binds_through_a_pattern`` was applied only to
    the LOCAL's name inside ``_resolves_to_the_bounded_resolver``, never to the
    two symbols ``_carries_a_read_bound`` trusts by identifier — and a LAMBDA's
    parameters were never inspected at all (the parameter check below is on
    ``FunctionDef``/``AsyncFunctionDef`` only). Both certified BOUNDED while the
    constructor received no read bound:

        match (lambda: {}):
            case _bounded_server_socket_kwargs: pass      # binds the RESOLVER name
        def f():
            socket_kwargs = _bounded_server_socket_kwargs()   # -> {} at runtime
            guarded_client(F, host='h', **socket_kwargs)      # scan said BOUNDED

        def f():
            g = (lambda _bounded_server_socket_kwargs:
                 guarded_client(F, host='h', **_bounded_server_socket_kwargs()))
            g(lambda: {})                                     # scan said BOUNDED

    So the pattern family is graded FIRST, for whatever ``name`` the caller asks
    about, and ``ast.Lambda`` parameters join the parameter check.
    """
    if _binds_through_a_pattern(tree, name):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Lambda):
            params = [*node.args.posonlyargs, *node.args.args,
                      *node.args.kwonlyargs, node.args.vararg, node.args.kwarg]
            if any(param is not None and param.arg == name for param in params):
                return True
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == name:
                return True
            params = [*node.args.posonlyargs, *node.args.args,
                      *node.args.kwonlyargs, node.args.vararg, node.args.kwarg]
            if any(param is not None and param.arg == name for param in params):
                return True
            continue
        if isinstance(node, ast.ClassDef):
            if node.name == name:
                return True
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            if any(_target_binds(target, name) for target in targets):
                return True
        # ⛔ NOT `ast.comprehension` (re-review, MEASURED): a comprehension target binds in the
        # comprehension's OWN implicit scope, so a nested `def` whose only "binding" is
        # `[0 for socket_kwargs in [{}]]` still reads OUR dict — exempting it certified BOUNDED
        # while the constructor received `{'host': 'h'}` with the bound stripped. A `for`/walrus in
        # the SAME scope really does bind, so those stay.
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.NamedExpr)):
            if _target_binds(node.target, name):
                return True
        elif isinstance(node, ast.ExceptHandler):
            if node.name == name:
                return True
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            # ⛔ `ast.AsyncWith` IS A DISTINCT NODE CLASS (review cycle 7, MEASURED):
            # grading only `ast.With` let `async with cm() as _bounded_server_socket_kwargs`
            # rebind the RESOLVER's name unseen, and the scan certified an unbounded
            # client for both the local-spread and the direct-spread shape. The `for`
            # branch above already pairs `For`/`AsyncFor`; this is its missing twin.
            if any(_target_binds(item.optional_vars, name)
                   for item in node.items if item.optional_vars is not None):
                return True
        # ⛔ AN IMPORT IS NOT AUTOMATICALLY THE LEGITIMATE BINDING
        # (#10893 review cycle 5, MEASURED). "any import is fine" accepted
        #     from my_helpers import _bounded_server_socket_kwargs
        # which binds the SAME NAME to a DIFFERENT MODULE's function: the scan
        # certified BOUNDED and the constructor received `{'host': 'h'}` — no
        # `socket_timeout` at all. So the SOURCE MODULE is graded, not the
        # presence of the statement. A star import is worse: it produces no
        # binding node for the name at all, so it is refused outright — this
        # file cannot see what `__all__` exported.
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                return True
            for alias in node.names:
                binds = (alias.asname == name if alias.asname is not None
                         else alias.name == name)
                if not binds:
                    continue
                # ⛔ THE MODULE IS NOT ENOUGH — THE SYMBOL IS GRADED TOO (review
                # cycle 8, MEASURED). `from tortoise.projection import
                # undeclared_handle_writes as _bounded_server_socket_kwargs` names the
                # resolver's own module and binds the resolver's name, and that symbol
                # is a real no-argument function returning `{}`
                # (`tortoise/projection/__init__.py:4811`) — a client with NO read
                # bound, certified BOUNDED. A module does not bind a name to a
                # definition; the ALIAS does.
                if node.module != _RESOLVER_HOME_MODULE or alias.name != name:
                    return True
        elif isinstance(node, ast.Import):
            # `import tortoise.projection as <name>` binds the name to a MODULE.
            if any((alias.asname or alias.name.split(".")[0]) == name
                   for alias in node.names):
                return True
    return False


def _own_scope_nodes(scope: ast.AST):
    """Every node of ``scope``'s OWN scope — never descending into a nested one.

    ⛔ ``ast.walk`` DESCENDS, and that certified a construction with no bound
    (measured): the "exactly ONE store" rule counted a store belonging to a
    SIBLING nested ``def``, so

        socket_kwargs = {}                      # module-level — the value actually read
        def f():
            def g():
                socket_kwargs = _bounded_server_socket_kwargs()
            guarded_client(F, host='h', **socket_kwargs)   # scan said BOUNDED

    passed while the constructor received the module global. A nested scope binds
    its OWN names, so its stores prove nothing about this one.

    ⛔ THE RESIDUAL, STATED: a construction that reads the name as a CLOSURE over an
    enclosing function's resolved local is now REFUSED, because that store is not in
    the construction's own scope. It is fail-closed and no production call site has
    the shape — every one of them resolves and consumes the dict in the same
    function — but it is an over-block rather than a proof, so it is named here and
    pinned as a fixture instead of being discovered as a surprise.
    """
    stack: list[ast.AST] = [scope]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.Lambda, ast.ClassDef)):
                continue            # a nested scope binds its own names
            stack.append(child)


def _nested_scopes(scope: ast.AST):
    """Every scope nested INSIDE ``scope``.

    ⛔ ``_own_scope_nodes`` never YIELDS a nested scope node — it skips it — so the
    nested scopes are the skipped CHILDREN of its own nodes, not a filter over its
    output. Filtering its output (the first cut of this helper) yields nothing and
    silently grades no nested scope at all.
    """
    for node in _own_scope_nodes(scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.Lambda, ast.ClassDef)):
                yield child


def _nested_scope_binds(scope: ast.AST, name: str) -> bool:
    """Does ``scope`` itself bind ``name`` (so its reads refer to its own value)?"""
    if isinstance(scope, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
        args = scope.args
    else:
        args = None
    if args is not None:
        params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        if any(param.arg == name for param in params):
            return True
        if (args.vararg is not None and args.vararg.arg == name) or \
                (args.kwarg is not None and args.kwarg.arg == name):
            return True
    # ⛔ A DECLARATION IS NOT A BINDING (review delta, MEASURED — it REGRESSED a refusal).
    # `nonlocal name` ANNOUNCES that the name refers to the ENCLOSING binding, so an `Assign` under
    # it writes OUR dict rather than creating a local. ⛔ ONLY `nonlocal`, NOT `global` (re-review,
    # MEASURED): a nested `global name` binds the MODULE name, and our dict is an enclosing
    # FUNCTION local for this predicate to have accepted it at all, so that shape cannot mutate what
    # we spread — including it was a false block, and the re-review measured the constructor
    # receiving the bound dict intact.
    # Counting the Assign as a local bind exempted exactly the one nested shape that provably
    # mutates what we spread:
    #
    #     def _refetch():
    #         nonlocal socket_kwargs
    #         socket_kwargs = {}        # our dict, emptied
    #     _refetch()
    #     guarded_client(F, host='h', **socket_kwargs)   # scan said BOUNDED
    #
    # The own-scope arm already refuses this declaration (`replaceable from another scope`); this
    # is the same fact one scope in, and the transitive nested rule must not exempt it.
    for node in _own_scope_nodes(scope):
        if isinstance(node, ast.Nonlocal) and name in node.names:
            return False
    for node in _own_scope_nodes(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = (node.targets if isinstance(node, ast.Assign)
                       else [node.target])
            if any(_target_binds(target, name) for target in targets):
                return True
        # ⛔ NOT `ast.comprehension` (re-review, MEASURED): a comprehension target binds in
        # the comprehension's OWN implicit scope, so a nested `def` whose only "binding" is
        # `[0 for socket_kwargs in [{}]]` still reads OUR dict — exempting it certified
        # BOUNDED while the constructor received `{'host': 'h'}` with the bound stripped.
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.NamedExpr)):
            if _target_binds(node.target, name):
                return True
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            if any(_target_binds(item.optional_vars, name)
                   for item in node.items if item.optional_vars is not None):
                return True
        # ⛔ A `global`/`nonlocal` DECLARATION IS THE OPPOSITE OF A LOCAL BINDING
        # (review cycle 8, MEASURED): it announces that the name refers to the ENCLOSING
        # (or module) binding, so counting it as "this scope binds it" skipped the
        # nested-read refusal for the one nested shape that provably reads OUR dict.
        elif (isinstance(node, ast.ExceptHandler) and node.name == name) or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                               ast.ClassDef)) and node.name == name):
            return True
    return False


def _resolves_to_the_bounded_resolver(scope: ast.AST | None, name: str,
                                      use_node: ast.AST,
                                      consumers: frozenset[str] | set[str]
                                      = _READ_ONLY_BOUNDS_CONSUMERS) -> bool:
    """Is ``name``, in ``scope``, assigned EXACTLY ONCE from the resolver and
    never handed to anything that could replace or mutate its bounds?

    ⛔ THIS IS WHAT STOPS THE SCAN GRADING AN IDENTIFIER. The former contract
    accepted a `**` spread whenever the string `socket_kwargs` appeared in it,
    so `**socket_kwargs` passed whatever that local held — `{}`, or the
    `{"socket_timeout": None}` this guard exists to reject.

    ⛔ EACH WIDENING WAS FORCED BY A MEASURED BYPASS, not by a hunch, and the
    rule is now structural rather than a list of edits:

    * returning on the FIRST matching assignment could not see a REBINDING;
    * inspecting assignment TARGETS could not see a MUTATION
      (``socket_kwargs["socket_timeout"] = None``);
    * inspecting only stores on the exact ``Name`` could not see a mutation
      routed through a CALL or an ALIAS — ``socket_kwargs.pop(
      "socket_timeout", None)``, ``.update(...)``, ``.setdefault(...)``,
      ``d = socket_kwargs`` then ``d[...] = None``, a helper that mutates it, a
      walrus / ``for`` / ``with`` target — each of which hands the construction
      site a dict with NO bound;
    * refusing every second mention outright also refused the REAL caller, whose
      key computation legitimately reads the same dict, so the read it needs is
      allowed explicitly (``_READ_ONLY_BOUNDS_CONSUMERS``).

    So: exactly ONE store, whose value is the resolver call; and every other
    mention must be a plain read that is not a sink — not a store target, not a
    subscript target (whose `Name` is a *Load*), not an ATTRIBUTE access at all
    (``p = socket_kwargs.pop`` extracts a bound mutator), not an alias, not a
    DEFAULT ARGUMENT (``def g(d=socket_kwargs)``), not an argument to any call
    except the key consumer, and not a name the scope declares ``global`` or
    ``nonlocal`` (which lets it be replaced from elsewhere).

    ⛔ THE RESIDUAL, STATED RATHER THAN IMPLIED: this is a STATIC scan, so it
    cannot see a mutation performed through a string-keyed dynamic write
    (``globals()["socket_kwargs"] = {}``, ``sys.modules``, ``eval``) or through
    C. ⛔ AND IT IS NOT TRUE THAT "every shape the AST exposes is refused" — an
    earlier cut of this paragraph claimed exactly that, and review cycle 7
    measured it false: a nested-scope ESCAPE (a class-body capture, a
    ``return socket_kwargs``, an attribute store) hands a mutator a reference
    this scope then passes to the constructor. Those ARE refused now
    (``_nested_mutation_exists`` grades sinks and escapes), but the claim is a
    statement about a LIST, not a proof over the AST: the enumerated class is
    the contract, and a shape nobody has thought of yet is a residual rather
    than a contradiction. Say so rather than asserting closure.
    """
    if scope is None:
        return False
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(scope):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    # ⛔ A LAMBDA PARAMETER THAT SHADOWS THE NAME is a binding the enclosing-scope walk
    # cannot see: `g = (lambda socket_kwargs: guarded_client(F, **socket_kwargs))`
    # receives the PARAMETER, whatever the outer scope holds, and the scan returned
    # True on it (measured). `ast.Lambda` is not a scope `_enclosing_function` resolves
    # to — that would refuse every construction merely SITTING inside a lambda — so the
    # shadowing is read off the path from the construction up to `scope`.
    path_node = parents.get(use_node)
    while path_node is not None and path_node is not scope:
        if isinstance(path_node, ast.Lambda):
            binds = [a.arg for a in path_node.args.posonlyargs
                     + path_node.args.args + path_node.args.kwonlyargs]
            if path_node.args.vararg is not None:
                binds.append(path_node.args.vararg.arg)
            if path_node.args.kwarg is not None:
                binds.append(path_node.args.kwarg.arg)
            if name in binds:
                return False      # the spread binds the PARAMETER, not the resolver
        path_node = parents.get(path_node)
    for node in _own_scope_nodes(scope):
        if isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return False        # replaceable from another scope
    # ⛔ A NESTED SCOPE CAN MUTATE OUR DICT, AND ITS READ IS THE MUTATION ROUTE
    # (review cycle 7, MEASURED). `_own_scope_nodes` excludes nested bodies so a
    # nested STORE cannot prove the outer scope — but the exclusion is symmetric,
    # so a nested scope's READ of the name was never graded at all. Three shapes
    # certified BOUNDED while the constructor received bounds with the read timeout
    # stripped (`{'host': 'h', 'socket_timeout': None, …}`) or none at all:
    #
    #     def f():
    #         socket_kwargs = _bounded_server_socket_kwargs()
    #         class C:                                  # executes at definition time
    #             socket_kwargs["socket_timeout"] = None   # LOAD_CLASSDEREF
    #         guarded_client(F, host='h', **socket_kwargs)  # scan said BOUNDED
    #
    # and the closure forms `def g(): socket_kwargs.pop(...)` / `g()`. The
    # `Global`/`Nonlocal` scan above is own-scope only and does not fire on an
    # UNDECLARED closure. Nothing legitimate is lost: every production call site
    # resolves and spreads inside ONE function, so a nested reader of the dict is
    # exactly the thing this guard must not certify.
    # ⛔ TRANSITIVE, NOT ONE LEVEL (review cycle 10, MEASURED). Iterating the nested
    # scopes DIRECTLY inside `scope` graded only depth 1, so a mention two levels down
    # reached a CALL — which the old `_nested_mutation_exists` deny-list did not
    # classify — and the construction still certified BOUNDED. Measured at depth 2
    # three ways (`def` inside `def`, a method inside a class body, a lambda inside a
    # nested `def`), each delivering a client with NO `socket_timeout` while its
    # depth-1 twin was correctly refused.
    stack = list(_nested_scopes(scope))
    while stack:
        nested = stack.pop()
        if _nested_scope_binds(nested, name):
            continue        # it rebinds the name locally; its reads are its own
        if any(isinstance(inner, ast.Name) and inner.id == name
               for inner in _own_scope_nodes(nested)):
            return False
        stack.extend(_nested_scopes(nested))
    # ⛔ A DEFAULT ARGUMENT BINDS THE DICT INTO ANOTHER SCOPE, and the OWN-SCOPE census
    # cannot see it: `def g(d=socket_kwargs)` sits syntactically inside the nested
    # `FunctionDef`, whose body `_own_scope_nodes` excludes, so the mention is neither
    # counted nor graded — measured (review cycle 6 follow-up): the scan returned True
    # for a dict the callee then stripped. The check is therefore over the WHOLE subtree,
    # independent of the census.
    for node in ast.walk(scope):
        if isinstance(node, ast.arguments):
            for default in [*node.defaults,
                            *(d for d in node.kw_defaults if d is not None)]:
                if any(isinstance(inner, ast.Name) and inner.id == name
                       for inner in ast.walk(default)):
                    return False
    mentions = [node for node in _own_scope_nodes(scope)
                if isinstance(node, ast.Name) and node.id == name]
    if not mentions or not any(node is use_node for node in mentions):
        return False

    stores = [node for node in mentions if not isinstance(node.ctx, ast.Load)]
    if len(stores) != 1:
        return False            # rebound, deleted, or unpacked into
    # ⛔ A `match` PATTERN BINDING IS A STORE THIS WALK CANNOT SEE (review cycle 4, MEASURED): the
    # binding is an `ast.MatchAs`/`MatchStar`/`MatchMapping.rest`, never an `ast.Name`, so it is
    # absent from `mentions` and `len(stores) == 1` still holds while the pattern's own `{}` reaches
    # the constructor. Same family as the `for`/`with`/`except` targets above, refused the same way.
    if _binds_through_a_pattern(scope, name):
        return False
    # ⛔ THE NESTED-SCOPE ARM IS TRANSITIVE NOW, SO THIS DENY-LIST IS GONE (review
    # cycle 10). `_nested_mutation_exists` graded only the SINKS it knew (a Store, an
    # Attribute, a Subscript) and called everything else harmless, so a mention two
    # levels down that reached a CALL walked through — and it also REFUSED a nested
    # scope that legitimately rebinds the name (`def g(socket_kwargs): return
    # socket_kwargs`), an over-block with no rule behind it. The caller's transitive
    # rule is strictly stronger: ANY mention in a nested scope that does not itself
    # rebind the name refuses, at ANY depth.
    # ⛔ AN IMPORT ALIAS IS THE THIRD BINDING THIS WALK CANNOT SEE (review cycle 5, MEASURED):
    # `from imphelper import EMPTY as socket_kwargs` and `import empty as socket_kwargs` bind through
    # `ast.alias`, which emits NO `ast.Name`, so `len(stores) == 1` held and the constructor received
    # the helper's `{}`. Measured through the live call path before this arm existed:
    #
    #     socket_kwargs = _bounded_server_socket_kwargs()
    #     from imphelper import EMPTY as socket_kwargs   # a second binding, invisible
    #     guarded_client(F, host='h', **socket_kwargs)   # scan said BOUNDED
    #
    # A legit caller never aliases an import to the spread's name, so refusing is free.
    if _binds_through_an_import(scope, name):
        return False
    store = stores[0]
    assigned_from_resolver = False
    for node in _own_scope_nodes(scope):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and node.targets[0] is store):
            assigned_from_resolver = _is_the_resolver_call(node.value)
    if not assigned_from_resolver:
        return False

    for node in mentions:
        if node is store:
            continue
        parent = parents.get(node)
        # ⛔ THE LOOP IS AN ALLOW-LIST, AND THE DEFAULT IS REFUSAL. Four cycles in
        # a row a DENY-list of parent node types was measured wrong: each cut
        # enumerated the shapes someone had already thought of (alias, subscript,
        # attribute-call, default argument) and the next walked past it — a dict
        # literal (`holder = {"d": name}` then `holder["d"].pop(...)`), a
        # conditional, `name or {}`, a walrus, four comprehension forms. The set of
        # expression nodes that can carry a reference cannot be enumerated safely,
        # so only these THREE shapes are permitted:
        #   (1) `**name` — the callee receives a COPY, so it cannot mutate ours,
        #       and one read may legitimately build SEVERAL clients (refusing that
        #       would push a caller back to a second resolution — the #2969
        #       straddle this predicate exists to prevent);
        #   (2) a positional argument to the ONE read-only key consumer;
        #   (3) a keyword argument to it.
        # Anything else — whatever its parent happens to be — is refused, so a
        # shape nobody anticipated fails closed by construction.
        if isinstance(parent, ast.keyword) and parent.value is node:
            call = parents.get(parent)
            if isinstance(call, ast.Call):
                if parent.arg is None:
                    continue                      # (1) a `**` spread
                if (isinstance(call.func, ast.Name)
                        and call.func.id in consumers):
                    continue                      # (3) a keyword to the consumer
            return False
        if isinstance(parent, ast.Call) and node in parent.args:
            if (isinstance(parent.func, ast.Name)
                    and parent.func.id in consumers):
                continue                          # (2) a positional to it
            return False
        return False
    return True


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    """The nearest enclosing FunctionDef/AsyncFunctionDef/Module body for ``node``.

    ⛔ DELIBERATELY NOT ``ast.Lambda``. Resolving a construction INSIDE a lambda to
    the lambda body would refuse every such construction, shadowing or not, because
    the name is then a free variable with no store in that scope — an over-block a
    review measured (the control arm in `test_every_product_client_is_
    constructed_with_a_read_bound`). Shadowing is checked on the PATH from the node
    up to this scope instead, where it is the only thing that matters.
    """
    current: ast.AST | None = node
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            return current
        current = parents.get(current)
    return ast.Module(body=[], type_ignores=[])


def _carries_a_read_bound(node: ast.Call, scope: ast.AST | None = None,
                          module: ast.AST | None = None,
                          resolver_home: bool = False) -> bool:
    """A bound is present as ``socket_timeout=…`` or as a ``**`` spread of the
    shared resolver (``**_bounded_server_socket_kwargs()``).

    ``socket_timeout=None`` is NOT a bound — it IS the #3065 bug written down.
    ``falkordb.FalkorDB.__init__`` defaults it to ``None`` and hands that to
    redis-py explicitly, so an explicit ``None`` is the same unbounded
    ``recv()`` that a missing kwarg is, and accepting it would let the exact
    forbidden shape ship green. Only the LITERAL is rejected: a name may
    resolve to a real number at runtime, and this is a static scan.

    A `**` spread is accepted either as the RESOLVER CALL ITSELF, or as a local
    that ``scope`` proves was assigned from that call — see
    ``_resolves_to_the_bounded_resolver``. ``scope`` defaults to ``None``, which
    makes a bare name a REFUSAL; every caller in this file passes the enclosing
    function so the resolution is real rather than assumed.

    ⛔ AND THE RESOLVER'S NAME MUST NOT BE SHADOWED IN ``module`` (review
    cycle 3, MEASURED). Checked HERE, once, so it covers BOTH spread shapes: a
    shadowed resolver certifies ``{}`` whether the site spreads the call
    directly (``**_bounded_server_socket_kwargs()``) or a local built from it.
    See ``_binds_without_an_import``. ``resolver_home`` marks the
    one module where those names' definitions ARE the real ones; ``module=None``
    (the synthetic fixtures) skips the check, and both systemic scans pass the
    tree.
    """
    # ⛔ THE CONSUMER EXEMPTION IS GRADED BY SYMBOL, NOT BY NAME
    # (#10893 review cycle 5, MEASURED). `_READ_ONLY_BOUNDS_CONSUMERS` is a set of
    # IDENTIFIERS, so a same-named local function that MUTATES the dict certified
    # BOUNDED while handing the constructor bounds with the read timeout stripped:
    #
    #     def _shared_server_client_key(host, port, username, password, ssl, bounds):
    #         bounds.pop("socket_timeout", None)          # "read-only", shadowed
    #         return (host, port, ssl)
    #
    # The tree is NOT affected today (the only `def` of that name is
    # `tortoise/projection/__init__.py:456` and it COPIES before popping), but an
    # exemption keyed on a name is not a guarantee, so any module that defines,
    # assigns or imports a consumer name from somewhere other than the resolver's
    # home refuses outright.
    # ⛔ `resolver_home` EXEMPTS ONE `def`, NOT A WHOLE 24k-LINE MODULE (review
    # cycle 9, MEASURED). Skipping BOTH checks whenever the file is the resolver's
    # home meant the shadow checks ran in no module at all for that file — and the
    # file is exactly where such a name can be redefined. So the exemption is
    # NARROWED: in the home module each trusted name must have EXACTLY ONE binding
    # and that binding must be its own `def`; anything else (a duplicate `def`, a
    # lambda, an import alias) empties the consumer set / sets `shadowed`.
    if resolver_home and module is not None:
        shadowed = not _is_the_single_def(module, _BOUNDED_RESOLVER)
        consumers: frozenset[str] | set[str] = (
            _READ_ONLY_BOUNDS_CONSUMERS
            if all(_is_the_single_def(module, consumer)
                   for consumer in _READ_ONLY_BOUNDS_CONSUMERS)
            else frozenset())
    else:
        shadowed = (module is not None
                    and _binds_without_an_import(module, _BOUNDED_RESOLVER))
        #: A consumer whose NAME is shadowed is not trusted as the read-only consumer
        #: (review cycle 4, MEASURED — see ``_binds_without_an_import``), so the
        #: permitted set empties and a mention of the name at that call refuses.
        consumers = _READ_ONLY_BOUNDS_CONSUMERS
        if (module is not None
                and any(_binds_without_an_import(module, consumer)
                        for consumer in _READ_ONLY_BOUNDS_CONSUMERS)):
            consumers = frozenset()
    # ⛔ EVERY keyword is graded, and a REFUSAL ANYWHERE WINS over an earlier
    # pass (#10893 review cycle 5, MEASURED). Returning on the first match let
    # `guarded_client(F, host=h, **socket_kwargs, socket_timeout=None)` and
    # `(..., **socket_kwargs, **{"socket_timeout": None})` certify BOUNDED: the
    # forbidden kwarg sits AFTER the spread. (CPython rejects such a call at
    # runtime, so no unbounded client actually shipped — but a guard whose
    # verdict on a construction it refuses is "BOUNDED" is not a guard.)
    bounded = False
    for kw in node.keywords:
        if kw.arg == "socket_timeout":
            if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                return False            # the #3065 bug written down
            bounded = True
        elif kw.arg is None:
            if shadowed:
                return False
            if _is_the_resolver_call(kw.value) or (isinstance(kw.value, ast.Name)
                    and _resolves_to_the_bounded_resolver(scope, kw.value.id,
                                                          kw.value, consumers)):
                bounded = True
            else:
                return False            # an unproven `**` spread is a refusal
    return bounded


def test_every_product_client_is_constructed_with_a_read_bound():
    """#3065's systemic pin: a product client cannot ship without a read bound.

    The defect was not "two call sites forgot a kwarg" — it was that each site
    re-derived its own socket policy, so adding a site silently added a hole.
    This guard closes that class for the construction shapes it recognises
    (see ``_constructs_a_client`` for what those are, and what it does NOT
    follow): a recognised construction in ``tortoise/`` carries a
    ``socket_timeout`` or the shared resolver, and the site inventory is pinned
    so a new one must be considered deliberately.
    """
    found: dict[str, int] = {}
    offenders: list[str] = []
    for path in sorted(PRODUCT_PKG.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = str(path.relative_to(REPO_ROOT))
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        aliases = _client_aliases(tree)
        #: The scan resolves a `**` spread's bare local to its assignment, so it
        #: needs the enclosing scope. One parent map per module, built once.
        parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _constructs_a_client(node, aliases):
                continue
            found[rel] = found.get(rel, 0) + 1
            if (not _carries_a_read_bound(
                    node, _enclosing_function(node, parents), tree,
                    rel == _RESOLVER_HOME)
                    and rel not in _BOUND_LIVES_ELSEWHERE):
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, (
        "FalkorDB client(s) constructed with no read bound — an unbounded "
        "recv() that a stalled server parks forever (#3065). Pass "
        "**_bounded_server_socket_kwargs() from tortoise.projection, or an "
        f"explicit socket_timeout: {offenders}")

    # Anti-vacuity: a scan that found nothing would pass the assert above
    # while guarding nothing (the #7053 class), and a NEW site must be an
    # explicit inventory edit rather than a silent addition.
    assert found == _EXPECTED_SITES, (
        "the client-construction inventory changed — a new raw client must be "
        "listed (and carry a bound) rather than silently joining the package: "
        f"found={found} expected={_EXPECTED_SITES}")


def test_every_product_falkordb_client_goes_through_the_guard_seam():
    """#6882: a raw ``FalkorDB(...)`` in the package reds — the wiring is pinned.

    The defect this prevents is MEASURED, not hypothetical: reverting
    ``guarded_client(FalkorDB, …)`` to a raw ``FalkorDB(…)`` at BOTH projection
    sites left the whole #3595 guard suite green (34 tests collected, 0 red),
    silently unguarding ``proj.db.select_graph(...)`` — the dominant path (SDK
    registry handles, ``hosted_api``, ``backup_sweep``, ``session_indexer``, the
    doctor probe). The read-bound scan above cannot catch it:
    :func:`_constructs_a_client` treats ``guarded_client(…)`` and ``FalkorDB(…)``
    as the SAME construction (both must carry a bound), so the seam itself was
    never asserted.
    """
    seam: dict[str, int] = {}
    raw: list[str] = []
    for path in sorted(PRODUCT_PKG.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = str(path.relative_to(REPO_ROOT))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _client_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            verb = _client_verb(node, aliases)
            if verb not in _FALKORDB_CLIENT_NAMES:
                continue
            if verb == _GUARD_SEAM:
                seam[rel] = seam.get(rel, 0) + 1
            else:
                raw.append(f"{rel}:{node.lineno}")

    assert not raw, (
        "FalkorDB client(s) constructed WITHOUT the #3595 guard seam — a raw "
        "FalkorDB(...) unguards every handle it yields (proj.db.select_graph, "
        "hosted_api, backup_sweep, session_indexer, the doctor probe) while the "
        "guard suite stays green. Build it with `guarded_client(FalkorDB, …)` "
        f"from tortoise.cypher_guard: {raw}")

    # Anti-vacuity + explicit inventory: a scan that found nothing would pass
    # the assert above while guarding nothing, and a NEW seam site must be a
    # deliberate inventory edit rather than a silent addition.
    assert seam == _EXPECTED_GUARD_SEAM_SITES, (
        "the guard-seam inventory changed — a new construction must be listed "
        f"(and routed through the seam): found={seam} "
        f"expected={_EXPECTED_GUARD_SEAM_SITES}")

    # Parity pin against the #3065 inventory: every seam site is also a
    # recognised construction site, so one edit cannot satisfy one scan while
    # silently skipping the other.
    for rel, count in _EXPECTED_GUARD_SEAM_SITES.items():
        assert _EXPECTED_SITES.get(rel, 0) >= count, (
            f"{rel} carries a guard-seam construction but is not counted in "
            "_EXPECTED_SITES — the two inventories have drifted")


def _spread_of(tree: ast.AST) -> ast.Call:
    """The one `guarded_client(...)` construction carrying a `**` spread."""
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "guarded_client"
                and any(k.arg is None for k in node.keywords)):
            return node
    raise AssertionError("fixture has no spread construction")


def test_the_guard_refuses_the_defect_it_exists_for_and_passes_the_real_shape():
    """The guard's CONTRACT, at the coarsest grain — two controls, not a shape catalogue.

    ⛔ THIS REPLACES A 749-LINE CATALOGUE OF FIXTURES, one per evasion shape a review
    round had found (dict literal, conditional, `or {}`, walrus, comprehensions,
    attribute extraction, default argument, `match` capture, lambda parameter, import
    alias, star import, `async with`, `global`/`nonlocal`, nested closure, class body,
    depth-2 nesting). Ten review cycles each added one more, and each new fixture
    pinned a SHAPE rather than a behaviour — the treadmill an owner ruling names
    (LANE-BRIEF-PREAMBLE, 2026-12-03): *"a test whose only job is to verify another
    test's plumbing (or a guard that exists to satisfy a guard) is the bloat this
    names — fix the seam, or delete the guard; do not add a third layer to watch the
    second"*, and *"10 overly granular tests are worse than 1 bigger test … coverage
    is counted in behaviours, never assertions"*.

    What actually protects the product is the PAIR below plus the two systemic arms
    over the real tree (`test_every_product_client_…`, `test_every_tool_surface_…`),
    which is where a real unbounded construction would be caught. The predicates
    themselves (`_carries_a_read_bound`, its allow-list, the transitive nested rule,
    the per-`def` home exemption) keep their full strength: this file no longer
    claims to grade every shape, it asserts that the defect is REFUSED and the real
    shape is ACCEPTED.
    """
    tree = ast.parse(
        "def f():\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n")
    call = _spread_of(tree)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    scope = _enclosing_function(call, parents)

    assert _carries_a_read_bound(call, scope, tree), (
        "the REAL shape — one resolver read, spread into the construction — must pass; "
        "if this reds, the guard refuses the only shape production uses")

    # The defect this guard exists for: a spread whose local is NOT the resolver's
    # output. #3065 is an unbounded `recv()` that parks the caller forever, silently.
    _bad = ast.parse(
        "def f():\n"
        "    socket_kwargs = {}\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n")
    _bad_call = _spread_of(_bad)
    _bad_parents: dict[ast.AST, ast.AST] = {}
    for _p in ast.walk(_bad):
        for _c in ast.iter_child_nodes(_p):
            _bad_parents[_c] = _p
    assert not _carries_a_read_bound(
        _bad_call, _enclosing_function(_bad_call, _bad_parents), _bad), (
        "an EMPTY local spread into a construction must be refused — that is #3065")

    # And the name is not the symbol: a `def` of the same name returns `{}`.
    _shadow = ast.parse(
        "def _bounded_server_socket_kwargs():\n"
        "    return {}\n"
        "def f():\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n")
    _sh_call = _spread_of(_shadow)
    _sh_parents: dict[ast.AST, ast.AST] = {}
    for _p in ast.walk(_shadow):
        for _c in ast.iter_child_nodes(_p):
            _sh_parents[_c] = _p
    assert not _carries_a_read_bound(
        _sh_call, _enclosing_function(_sh_call, _sh_parents), _shadow), (
        "a SHADOWED resolver must be refused — the guard grades where the name came "
        "from, not its spelling")



def test_every_bound_elsewhere_claim_names_a_live_test():
    """An exemption may not outlive the test that justifies it.

    ``_BOUND_LIVES_ELSEWHERE`` is the one place where a construction with no
    visible bound is allowed through, so the proof it carries has to exist:
    otherwise the entry rots into a silent hole of exactly the shape #3065 was.
    
    The proving test may be written either way this repo writes tests — a
    ``class`` (``::TestX``) or a bare ``def test_…`` (#8118: the graph-viz
    builder's proof is a function) — so both spellings are accepted and neither
    lowers the bar: the symbol has to be DEFINED in the named file.
    """
    for rel, node_id in _BOUND_LIVES_ELSEWHERE.items():
        path = REPO_ROOT / rel
        assert path.exists(), f"exempt site is gone: {rel}"
        assert "::" in node_id, ("an exemption must name its proving test, "
                                 f"not a bare file: {node_id!r}")
        test_file, _, test_name = node_id.partition("::")
        # ``Class::test`` and ``test`` are both valid node ids; the SYMBOL is
        # the last segment either way.
        symbol = test_name.rpartition("::")[2]
        assert symbol, f"no test named for {rel}"
        src = (REPO_ROOT / test_file).read_text(encoding="utf-8")
        assert f"class {symbol}" in src or f"def {symbol}" in src, (
            f"the test proving {rel}'s bound is elsewhere no longer exists: "
            f"{node_id}")
        assert "socket_timeout" in src, (
            f"{test_file} no longer mentions socket_timeout — the bound that "
            f"justifies exempting {rel} may be gone")


# ═══════════════════════════════════════════════════════════════════════════
# 5. #8118 — the same class OUTSIDE the product package
# ═══════════════════════════════════════════════════════════════════════════

#: The roots #8118 closes the scan over. #3065's scope was deliberately
#: ``tortoise/`` only; the identical defect survived in the tool surfaces beside
#: it, which is what an unscanned root looks like: five sites the issue body
#: listed, and FOUR more the re-measurement found (``tools/ask_shape_rate.py``,
#: ``tools/graph_write_repair.py``, ``graph-scripts/smoke_test.py`` — and the
#: graph-viz boot, which is unbounded through an env→kwargs builder rather than
#: at the constructor). MEASURED on ``origin/main`` @ ``43e5529a3``: 15
#: recognized constructions, 9 of them carrying no read bound.
TOOL_SURFACE_ROOTS = ("tools", "graph-scripts", "apps")

#: Every recognized construction in those roots, pinned per file. A NEW site
#: reds this guard twice over (absent from the map, or a changed count), which is
#: the point — a silently growing inventory is an inventory that already drifted.
#: ``tortoise/`` keeps its own map above; this one is separate on purpose, so a
#: change of SCOPE is a visible edit to this file rather than a wider loop.
_EXPECTED_TOOL_SITES = {
    "apps/graph-viz/server/main.py": 1,          # the viz boot client (bound via its builder)
    "graph-scripts/audit_graph.py": 1,           # the shallow audit's shared client
    "graph-scripts/audit_graph_deep.py": 1,      # the deep audit's shared client
    "graph-scripts/business_map_13880/file_map.py": 1,  # #13953: the fill-in's read-back `redis.from_url` (#13913 landed it unbounded, and this row was missed with it — the guard found the offender while the inventory stayed green on absence). Bound with `**_bounded_server_socket_kwargs()`, the same resolver the sibling graph-scripts take.
    "graph-scripts/context_removal_audit.py": 1,  # pre-existing 5s/120s literals
    "graph-scripts/merge_endometriosis.py": 1,   # the one-off data merge
    "graph-scripts/parity_sample.py": 1,         # pre-existing 5s/120s literals
    "graph-scripts/pre_migration_snapshot.py": 2,  # two pre-existing bounded sites
    "graph-scripts/smoke_test.py": 1,            # the server-mode liveness client
    "tools/ask_shape_rate.py": 1,                # the scratch-graph GRAPH.DELETE
    "tools/backfill_graph_turns.py": 1,          # #10017's read-only pre-delete census
    "tools/cache_eviction_census.py": 2,         # #10976's INFO client + the measurement handle
    "tools/dod_5090_probe.py": 1,                # #10465's GRAPH.LIST on the census handle
    "tools/cypher_diff_harness.py": 3,          # #13098's seed / verdict / bench clients, bounded by #13211 (the issue that governs this fix; #13140 is the defect's origin — ⛔ NOT #13163, which is `tools/text_gate_13099.py`'s pair and never mentions this harness). All three are `**_bounded_server_socket_kwargs()`, and they were unbounded on `origin/main`, which is what redded this guard for the whole tree. ⛔ ONE row, not two: an earlier resolution of this branch bound this key TWICE in this same literal (#13140's comment and this one), and Python keeps the LAST binding — so the first row was dead data no edit could redden (#13102 review round 8, F1).
    "tools/edge_census.py": 2,                   # GRAPH.LIST + the measurement handle
    "tools/embedding_residual_scan.py": 1,      # #11642's read-only dense-leg scan (bound: `**_bounded_server_socket_kwargs()`)
    "tools/fault_in_13103.py": 1,            # #13103's acceptance probe: the cache-side seed + measurement
                                                # handle (bound: `**_bounded_server_socket_kwargs()`, the
                                                # product's ONE resolver — not a re-spelled literal)
    "tools/graph_write_repair.py": 2,            # per-DB scan client + the repair client
    "tools/graphevent_home.py": 1,               # #13094's change-feed reader census: the graph-side handle (`_graph_connection`, the `FalkorDB.from_url` construction). #14164 landed the file with NO read bound, so this guard reddened on `main`'s own tree — and on every fold of it — until the bound was added here: `**_bounded_server_socket_kwargs()`, the package's ONE resolver, so `TORTOISE_DB_SOCKET_TIMEOUT` / `TORTOISE_DB_SOCKET_CONNECT_TIMEOUT` reach it too. ⛔ The row is the INVENTORY half of #8118, not decoration: without it the anti-vacuity assert reds on the very file the bound was added to.
    "tools/longmem_eval/server_posture.py": 1,   # pre-existing, already resolver-bound
    "tools/measure_4211_session_hierarchy.py": 2,  # #4211's census instrument: the READ-ONLY embedded copy (`_open_embedded`) and the live handle (`_open_live`). Both were constructed with NO read bound when the tool landed — 0% CPU in `recv()` against a stalled engine, on a tool whose whole contract is "measure and change nothing" — which is the two-site offence this inventory exists to make visible. ⛔ The two sites take DIFFERENT resolvers, and that is deliberate, not an oversight: `_open_live` (host lane) splats `**_bounded_server_socket_kwargs()` INLINE, while `_open_embedded` (unix-socket lane) passes `socket_timeout=` from `_socket_timeouts()` because redis-py DROPS `socket_connect_timeout` on that branch — the server pair there would wire a connect bound that does not exist (see that helper's own "NOT for the embedded (unix-socket) lane" clause, and `projection`'s embedded branch, which uses the same two helpers this site uses).
    "tools/ram_window_census.py": 2,            # #13084's INFO/DUMP handle + the RESTORE probe's client (both `**_bounded_server_socket_kwargs()`)
    "tools/reap_local_test_graphs.py": 1,  # _connect passes the server socket bounds to guarded_client
    "tools/text_gate_13099.py": 2,              # #13107's seed client + the arms' measurement client (both `**_bounded_server_socket_kwargs()`)
    "tools/vector_parity_13906.py": 1,          # #13906's read-only graph leg (`GraphStore`), bound: `**_bounded_server_socket_kwargs()` on the `FalkorDB(...)` construction — without this row the inventory assert reds on the very file the bound was added to (#8118's "a new raw client must be listed here (and carry a bound)")
}


def test_every_tool_surface_client_is_constructed_with_a_read_bound():
    """#8118's systemic pin: the bound is not a product-package privilege.

    ``tools/edge_census.py`` is the sharpest case — its contract is "read a live
    production graph and change nothing", so an unbounded ``recv()`` against a
    stalled engine (the #2969 defrag loop, #2838's MERGE lock) is precisely the
    outcome a caller cannot tolerate: the process stays alive at 0% CPU, prints
    nothing, and exits nothing. ``apps/graph-viz/server/main.py`` is the same
    shape on a user-facing boot path, retried 30 times.

    Scope: ``tools/``, ``graph-scripts/``, ``apps/``. ``tests/`` and any
    ``tests/`` subdirectory are excluded — test-owned fixtures are not product or
    tool surfaces (and ``apps/graph-viz/tests/`` would otherwise be scanned by
    virtue of its parent). ``battery/``, ``benchmarks/``, ``services/``,
    ``integrations/``, ``client/`` and ``spike/`` were measured on
    ``origin/main`` @ ``43e5529a3`` and carried ZERO unbounded constructions, so
    they are not scanned here; adding a root is a deliberate edit to
    ``TOOL_SURFACE_ROOTS``.
    """
    found: dict[str, int] = {}
    offenders: list[str] = []
    for root in TOOL_SURFACE_ROOTS:
        root_path = REPO_ROOT / root
        assert root_path.is_dir(), f"scan root is gone: {root}"
        for path in sorted(root_path.rglob("*.py")):
            if "__pycache__" in path.parts or "tests" in path.parts:
                continue
            rel = str(path.relative_to(REPO_ROOT))
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
            aliases = _client_aliases(tree)
            #: The SAME scope-aware read as the product scan above. Without it a
            #: local spread is green in `tortoise/` and RED in `tools/` — one
            #: shape, two verdicts, which pushes the next fixer into bending
            #: production code for the scan (the pressure this widening exists
            #: to remove). `scope=None` makes every bare name a refusal.
            parents: dict[ast.AST, ast.AST] = {}
            for parent in ast.walk(tree):
                for child in ast.iter_child_nodes(parent):
                    parents[child] = parent
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not _constructs_a_client(
                        node, aliases):
                    continue
                found[rel] = found.get(rel, 0) + 1
                if (not _carries_a_read_bound(
                        node, _enclosing_function(node, parents), tree,
                        rel == _RESOLVER_HOME)
                        and rel not in _BOUND_LIVES_ELSEWHERE):
                    offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, (
        "raw FalkorDB/redis client(s) in the tool surfaces constructed with no "
        "read bound — ``falkordb`` defaults ``socket_timeout=None`` and hands it "
        "to redis-py explicitly, so the read is UNBOUNDED and a stalled server "
        "parks the process in recv() forever (#8118, same defect as #3065). Pass "
        "**_bounded_server_socket_kwargs() from tortoise.projection, or an "
        f"explicit socket_timeout: {offenders}")

    # Anti-vacuity + explicit inventory (#7053/#1349 class): a scan that found
    # nothing would pass the assert above while guarding nothing.
    assert found == _EXPECTED_TOOL_SITES, (
        "the tool-surface client inventory changed — a new raw client must be "
        "listed here (and carry a bound) rather than silently joining the tool "
        f"surfaces: found={found} expected={_EXPECTED_TOOL_SITES}")


def test_the_expected_site_maps_carry_NO_duplicate_key():
    """#13102 review round 8 (F1): a repeated key is a row NO mutation can redden.

    ``_EXPECTED_TOOL_SITES`` briefly bound ``tools/cypher_diff_harness.py`` TWICE
    — a merge resolution that kept both sides' provenance comments. Python keeps
    the LAST binding, so the earlier row was unreachable data: the map still READ
    as "both of these were verified" while one of them could not fail, which is
    the one failure mode this inventory exists to prevent. Nothing else catches
    it either: pyflakes reports a repeated dict key only when the VALUES differ,
    and both literals were ``3`` — which is how it survived five review rounds.

    Asserted over EVERY ``_EXPECTED*`` dict literal in this file, so the next
    conflict resolution that keeps both sides reds here instead of quietly
    widening a manifest. RED on the pre-fix tree (that literal carried the dup).
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    checked: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if not any(n.startswith("_EXPECTED") for n in names):
            continue
        checked.append(names[0])
        keys = [k.value for k in node.value.keys if isinstance(k, ast.Constant)]
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        assert not duplicates, (
            f"{names[0]} binds {duplicates} more than once — Python keeps the LAST "
            "binding, so every earlier row is dead data no edit to it can redden. "
            "Merge the rows (one key, one count, one comment): a duplicate is what "
            "a conflict resolution that keeps both sides produces, and a manifest "
            "that reads as coverage without being able to fail is worse than no "
            "manifest at all")
    assert len(checked) >= 3, (
        f"expected at least 3 _EXPECTED* maps in this file, parsed {checked} — a scan "
        "that reads none of them guards nothing")


def _graph_viz_connection_module(monkeypatch):
    """Load ``apps/graph-viz/server/connection.py`` WITHOUT importing main.py.

    ``main.py`` connects at import time, so the builder is loaded by path — the
    same seam its own unit test uses.
    """
    import importlib.util

    path = REPO_ROOT / "apps" / "graph-viz" / "server" / "connection.py"
    spec = importlib.util.spec_from_file_location("gviz_connection_8118", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("FALKORDB_HOST", "FALKORDB_PORT", "FALKORDB_USERNAME",
                 "FALKORDB_PASSWORD", "FALKORDB_SSL",
                 "TORTOISE_DB_SOCKET_TIMEOUT",
                 "TORTOISE_DB_SOCKET_CONNECT_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    return module


def test_the_graph_viz_kwargs_builder_carries_the_bounded_read(monkeypatch):
    """#8118: the exemption behind ``apps/graph-viz/server/main.py``'s proof.

    ``main.py`` builds its boot client as ``FalkorDB(**build_connection_kwargs())``,
    so the bound cannot appear at the call node — the deliberate placement is the
    env→kwargs BUILDER, which is the seam a test can observe without booting a
    connection. This pins that the builder actually supplies it, so the exemption
    is a claim with a live test behind it rather than a waiver.
    """
    mod = _graph_viz_connection_module(monkeypatch)
    kwargs = mod.build_connection_kwargs()

    assert kwargs["socket_timeout"] is not None, (
        "the viz boot client would carry socket_timeout=None — the unbounded "
        "recv() #8118 exists to kill, on a path that retries it 30 times")
    assert kwargs["socket_timeout"] > 0
    assert kwargs["socket_connect_timeout"] is not None
    assert kwargs["socket_connect_timeout"] > 0
    # The endpoint contract is untouched: the bound is not a re-plumbing.
    assert kwargs["host"] == "localhost"
    assert kwargs["port"] == 16379


def test_the_graph_viz_builder_takes_its_bound_from_the_product_resolver(monkeypatch):
    """The operator knobs must reach the viz server, not a second policy.

    A builder that hard-codes its own seconds is the exact drift #8118 is about
    — bounded, but blind to ``TORTOISE_DB_SOCKET_TIMEOUT`` — so the knob winning
    is what proves the resolver (and not a literal) is the source.
    """
    mod = _graph_viz_connection_module(monkeypatch)
    monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", "3")
    monkeypatch.setenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", "0.5")

    kwargs = mod.build_connection_kwargs()

    assert kwargs["socket_timeout"] == 3.0
    assert kwargs["socket_connect_timeout"] == 0.5


def test_graph_viz_fallback_matches_the_product_defaults(monkeypatch):
    """The standalone-deploy fallback is pinned EQUAL to the product defaults.

    The viz server ships its own ``requirements.txt`` with no ``tortoise``, so the
    resolver cannot be a hard import and a fallback must exist. An unpinned
    fallback would be a second policy — the defect class this whole file is about
    — so a change to either side without the other is this red test.
    """
    from tortoise.projection import (
        _DB_CONNECT_TIMEOUT_DEFAULT,
        _DB_SOCKET_TIMEOUT_DEFAULT,
    )

    mod = _graph_viz_connection_module(monkeypatch)
    assert mod.FALLBACK_SOCKET_CONNECT_TIMEOUT == _DB_CONNECT_TIMEOUT_DEFAULT
    assert mod.FALLBACK_SOCKET_TIMEOUT == _DB_SOCKET_TIMEOUT_DEFAULT


#: ⛔ ONE TEST, MANY INPUTS — the granularity the 749-line catalogue got wrong, without giving
#: up DISCRIMINATION. The owner ruling the two-control test above cites is about *one fixture per
#: shape* ("10 overly granular tests are worse than 1 bigger test … coverage is counted in
#: behaviours, never assertions"); it is not a licence for the guard's arms to go ungraded, which is
#: what the collapse left: neutering the store census, the allow-list default, the shadowed-consumer
#: set, the pattern family, the import alias, the nested-scope rule or the own-scope
#: `global`/`nonlocal` refusal all left the suite GREEN (measured, review delta). This is ONE
#: behaviour ("an unproven read bound is refused") over a table of inputs — the bigger test the
#: ruling asks for, not a third layer watching the second.
_BOUND_REFUSALS = (
    # (source fragment inserted after the resolver read, why)
    ("    socket_kwargs = {}\n", "a REBOUND local"),
    ("    socket_kwargs['socket_timeout'] = None\n", "a MUTATED subscript"),
    ("    _p = socket_kwargs.pop\n    _p('socket_timeout', None)\n", "an EXTRACTED bound method"),
    ("    strip(bounds=socket_kwargs)\n", "a KEYWORD argument to a non-consumer"),
    ("    _kill(socket_kwargs)\n", "a POSITIONAL argument to a non-consumer"),
    ("    from imphelper import EMPTY as socket_kwargs\n", "an IMPORT ALIAS rebinding"),
    ("    match {'b': {}}:\n        case {'b': socket_kwargs}:\n            pass\n",
     "a `match` MAPPING capture"),
    ("    match []:\n        case [*socket_kwargs]:\n            pass\n", "a `match` STAR pattern"),
    ("    match {}:\n        case {**socket_kwargs}:\n            pass\n", "a `match` REST pattern"),
    ("    def g():\n        socket_kwargs.pop('socket_timeout', None)\n    g()\n",
     "a nested CLOSURE sink"),
    ("    class C:\n        socket_kwargs['socket_timeout'] = None\n", "a CLASS BODY"),
    ("    def g():\n        nonlocal socket_kwargs\n        socket_kwargs = {}\n    g()\n",
     "a `nonlocal` REBIND"),
    ("    def give():\n        return socket_kwargs\n    g = give()\n"
     "    g.pop('socket_timeout', None)\n", "a nested RETURN escape"),
    # ⛔ A COMPREHENSION TARGET IS NOT A BINDING OF THIS SCOPE (re-review, MEASURED): Python binds it
    # in the comprehension's own implicit scope, so the nested body still reads OUR dict — and this
    # row is why `ast.comprehension` is not in `_nested_scope_binds`' census.
    ("    def g():\n        [0 for socket_kwargs in [{}]]\n"
     "        socket_kwargs.pop('socket_timeout', None)\n    g()\n",
     "a COMPREHENSION target that does not bind, followed by a sink"),
)


def _bound_in_source(src: str, *, resolver_home: bool = False) -> bool:
    """Does the guard certify the construction in ``src`` as read-bounded?"""
    tree = ast.parse(src)
    call = _spread_of(tree)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return _carries_a_read_bound(
        call, _enclosing_function(call, parents), tree, resolver_home)


def test_an_unproven_read_bound_is_refused_across_the_evasion_families():
    """One behaviour, a table of inputs — and every arm behind it is DISCRIMINATING.

    Each row below was measured to be REFUSED, and each row is the reason one specific arm exists:
    neutering that arm turns its row green (this is how the review-delta sweep found the arms
    ungraded). The controls at the end mean the test cannot be satisfied by refusing everything.

    ⚠️ TWO ARMS ARE REDUNDANT WITH THE ALLOW-LIST AND CANNOT BE PINNED BY A ROW: the "exactly ONE
    store" census and the keyword-to-a-non-consumer branch. Measured, neutering either leaves every
    row green, because the allow-list's trailing `return False` refuses the same shapes anyway. The
    rows still pin the BEHAVIOUR (which is the contract) but they are not offered as discrimination
    for those two lines — a reader should know which arms are load-bearing. The `global`/`nonlocal`
    shapes, by contrast, are load-bearing twice over: the own-scope arm refuses a construction under
    a `global` declaration, and `_nested_scope_binds`'s declaration arm refuses a nested `nonlocal`
    REBIND (that one REGRESSED when the transitive rule first landed — a `nonlocal` assign was
    counted as a local bind, which is the exact inversion the declaration means).
    """
    for fragment, why in _BOUND_REFUSALS:
        src = ("def f():\n"
               "    socket_kwargs = _bounded_server_socket_kwargs()\n"
               f"{fragment}"
               "    guarded_client(F, host='h', **socket_kwargs)\n")
        assert not _bound_in_source(src), (
            f"{why} hands the constructor a dict with no proven read bound — the #3065 "
            "`recv()` hang ships green if this is accepted")

    # Controls: the one shape production uses, and one read that is not an evasion.
    assert _bound_in_source(
        "def f():\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n")
    assert _bound_in_source(
        "def f():\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    def _unrelated():\n"
        "        return 1\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n"), (
        "a nested scope that never mentions the dict must not block the spread")

    # The construction's OWN scope declaring `global` — the arm that refuses it is separate from
    # the nested-scope rule, and neutering it ACCEPTS this shape (measured), so it is pinned here
    # with the module-global it reads.
    assert not _bound_in_source(
        "socket_kwargs = {}\n"
        "def f():\n"
        "    global socket_kwargs\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n"), (
        "a `global` declaration in the construction's own scope makes the local replaceable from "
        "anywhere — remove that arm and this is ACCEPTED with the constructor receiving `{}`")

    # The narrowed home-module exemption: a DECORATED resolver binds the decorator's
    # return value, so it is a second binding and must be refused even in its own module.
    assert not _bound_in_source(
        "@_wrap\n"
        "def _bounded_server_socket_kwargs(): return {'socket_timeout': 1}\n"
        "def f():\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n", resolver_home=True), (
        "a DECORATED resolver is a second binding — the name receives the decorator's "
        "return value, not the `def`")
    assert _bound_in_source(
        "def _bounded_server_socket_kwargs(): return {'socket_timeout': 1}\n"
        "def f():\n"
        "    socket_kwargs = _bounded_server_socket_kwargs()\n"
        "    guarded_client(F, host='h', **socket_kwargs)\n", resolver_home=True), (
        "the resolver's own UNDECORATED `def` is what the home exemption exists for")
