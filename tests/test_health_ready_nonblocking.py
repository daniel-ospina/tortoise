"""#2988 — /health/ready must never block the event loop.

Production, 2026-09-11: every route in the process (``/openapi.json`` included)
timed out for 15 minutes while ``/proc/loadavg`` was 0.01 and the database
answered PING in 0.38s — an idle process blocked on I/O with the loop held.
Cause: ``health_ready`` ran both plane probes as SYNCHRONOUS calls in the
coroutine body, so one stalled socket froze the whole process, and every deploy
curls this endpoint (a self-inflicted outage vector).

Two complementary guards:

* the AST pins — structural, so the old shape cannot come back through a
  refactor that keeps the observable response intact (a behavioural test alone
  cannot see the difference: the response is identical when nothing stalls);
* the behavioural tests — prove the added indirection actually works, and that
  a hung probe is REPORTED (503) instead of waited out.
"""

from __future__ import annotations

import ast
import asyncio
import math
import re
import time
import tomllib
from pathlib import Path

import pytest
from fastapi import HTTPException

# Shared with the #3718 guard (#4625 review F1): one home for the "is this
# nested def invoked on the loop?" decision, so Guard A cannot stay blind to
# a locally defined closure the route calls while Guard B sees it.
from tests._loop_ast import nested_defs_invoked_on_loop as _nested_defs_invoked_on_loop

REPO = Path(__file__).resolve().parent.parent
HOSTED_API = REPO / "tortoise" / "hosted_api.py"
SELFHOST = REPO / "tortoise" / "selfhost.py"
SUPABASE_CONTROL = REPO / "tortoise" / "supabase_control.py"


def _ancestors(node: ast.AST, parents: dict[int, ast.AST]):
    """Walk from ``node`` up to the root, yielding each ancestor."""
    current = parents.get(id(node))
    while current is not None:
        yield current
        current = parents.get(id(current))


def _handler(name: str, source: Path = HOSTED_API) -> ast.AsyncFunctionDef:
    tree = ast.parse(source.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {source.name}")


def _parents(node: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)}


def _walk_own_body(node: ast.AST):
    """Walk the coroutine's OWN statements, not the bodies of functions it
    dispatches. A probe nested in the handler is exactly where the synchronous
    call is supposed to live — flagging it would make the pin unsatisfiable and
    would push the real call back onto the loop.
    """
    for stmt in getattr(node, "body", []):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        yield from ast.walk(stmt)


# ── structural pins ────────────────────────────────────────────────────────


def test_handler_makes_no_direct_query_call():
    """``.query(...)`` is synchronous network I/O — it belongs in the module
    level probes, never in the coroutine body. This is the exact line that
    caused the outage (``sdk._get_proj().g.query("RETURN 1")``), and its
    control-plane sibling."""
    node = _handler("health_ready")
    offenders = [
        n.lineno
        for n in _walk_own_body(node)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "query"
    ]
    assert not offenders, (
        f"health_ready calls .query(...) directly at line(s) {offenders} — "
        "that runs synchronous network I/O on the event loop and freezes every "
        "other request (#2988)"
    )


# ── #3498: NAME-BASED control-plane offload guard ──────────────────────────
#
# The #2988 pin above matches ``ast.Attribute`` / ``attr == "query"`` inside
# ONE handler. It cannot see a bare ``Name`` call (``user_memberships(cp, uid)``),
# it cannot see a middleware body, and it cannot see any handler but
# ``health_ready`` — which is exactly how the #3498 auth/REST blockers survived
# it. This pin is NAME-BASED: every ``AsyncFunctionDef`` body (a Starlette
# middleware ``dispatch`` is one) is scanned for a direct call to a blocking
# control-plane seam helper. Such a call is allowed only inside an offload
# boundary — the #3498 ``_cp_offload`` / ``monitoring.run_control_plane_call``
# seam, or the pre-existing ``run_on_daemon_worker`` / ``asyncio.to_thread``.
#
# BOUNDARY, stated rather than implied: the guarded set is DERIVED, not
# declared — ``_supabase_control_blocking_names()`` walks ``supabase_control``'s
# call graph and returns every function that transitively reaches the
# synchronous HTTP client, so a new helper enters the guarded set automatically
# rather than waiting for a list edit. The data-plane FalkorDB ``.query(...)``
# sites are #3086's lane. What this pin DOES do is fail on the *next* call site
# that uses one of those helpers — the way this defect regrew three times
# (#2988, #3035, #3086).
#
# LIMIT, stated: the scan walks ASYNC bodies, so a blocking call inside a SYNC
# helper reached from an async body is not visible here (that was the removed
# ``_session_pinned_org`` lazy-read shape; it is pinned directly by
# ``test_session_pinned_org_is_a_pure_predicate``). The on-loop calls that
# remain in an async body are exempted MECHANICALLY by
# ``_ORG_MINT_LOCK_RESIDUAL``: each is proven to sit inside an
# ``async with _org_mint_lock_bounded(...):`` section, so the exemption is a
# property of the code rather than a declaration.

#: The §A1-confirmed seam helpers whose sites must stay OFF the loop. Every name
#: still has to resolve (``test_routed_seam_helper_names_still_exist``) and none
#: of them may reappear on the loop (the floor below stops the set shrinking to
#: nothing).
_A1_CONFIRMED_SEAMS = frozenset({
    "resolve_api_key", "update_last_used", "user_memberships",
    "_orgs_row_fail_soft", "_track_analytics_event", "_github_repos_count",
})

#: Helpers this change ROUTES in addition to §A1 (the session/DI seams
#: ``_membership_org`` / ``_org_node`` / ``_require_owner_admin`` and the
#: key-write/login/claim/invite-info lanes). If a name leaves the set its routed
#: sites lose their regression guard, so the pin asserts they stay.
_ROUTED_SESSION_SEAMS = frozenset({
    "membership_for_user_org", "org_by_id", "api_key_by_id",
    "set_dashboard_key_login", "set_api_key_enabled", "set_api_key_name",
    "set_api_key_scopes", "_org_node_sync_limits", "_resolve_signup_token",
    "invitation_info_by_token",
})

#: The ONLY on-loop control-plane helper calls left, as
#: (enclosing_async_function, callee). ``revoke_api_key`` / ``active_api_keys``
#: / ``insert_api_key`` are routed EVERYWHERE ELSE, so a name-based allowlist
#: would silently re-open those sites.
#:
#: The exemption is MECHANICAL, not declared. The guard resolves every
#: offender's call LINE and asserts it falls inside an
#: ``async with _org_mint_lock_bounded(...):`` body: the mint section runs under
#: a synchronous ``threading.Lock``, and the module comment above
#: ``_org_mint_lock`` says an ``await`` inside it requires converting the lock to
#: a per-org ``asyncio.Lock`` (or porting the mint to the single SQL RPC) — a
#: design change of a security-critical mint path deliberately left to its own
#: change. So a call inside the lock cannot be offloaded, and a call OUTSIDE it
#: fails however it is spelled: a 4th ``active_api_keys`` added outside the lock
#: dedupes into the same ``(function, callee)`` pair, so set membership alone
#: would let it through; the line-range check is what stops it.
_ORG_MINT_LOCK_RESIDUAL = frozenset({
    # #1879 collapsed this lane's critical section into ONE `mint_session_key`
    # RPC (the DB-side lock does the serialization), so the single on-loop call
    # that remains is that RPC — see the module comment above _org_mint_lock.
    ("_session_key_supabase", "mint_session_key"),
})

#: Callees that OFFLOAD their argument — a call nested inside one of these is
#: not on the loop, so the walk does not descend into it. ``_oauth_offload``
#: (#3669) is the OAuth-lane wrapper over the same seam (it calls ``_cp_offload``
#: on the dedicated ``oauth`` pool), so it is a boundary for the same reason;
#: ``_graph_offload`` (#3773) is the DATA-PLANE wrapper over the same seam (the
#: dedicated ``graph`` pool).
OFFLOAD_BOUNDARY_CALLEES = frozenset({
    "_cp_offload", "_oauth_offload", "_graph_offload",
    "run_control_plane_call", "run_on_daemon_worker", "to_thread",
    # #10602 / #16804: the dedicated READ / WRITE lanes. Both run the callable
    # on a worker via `run_control_plane_call(fn, pool=...)`, so a call handed
    # to either is OFF the loop and must not enter the on-loop census.
    "_read_offload", "_write_offload",
})


def _callee_name(func: ast.expr) -> str | None:
    """The bare name of a call target — ``Name.id``, or the attribute for
    ``asyncio.to_thread`` / ``monitoring.run_control_plane_call``."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _module_aliases(tree: ast.AST) -> dict[str, str]:
    """Module-level ``from ... import X as Y`` aliases (Y → X)."""
    aliases: dict[str, str] = {}
    for stmt in getattr(tree, "body", []):
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
    return aliases


def _body_import_aliases(node: ast.AST) -> dict[str, str]:
    """``from ... import X as Y`` aliases at ANY depth of ``node``'s body.

    The #4350 review found the detector resolved block-local aliases NOWHERE:
    ``from tortoise.supabase_control import org_by_id as _org_by_id`` inside an
    ``if`` left the call recorded as the opaque alias ``_org_by_id``, so an
    alias imported anywhere but the body's top level defeated the name guard.

    A nested ``def``/``async def``/``class`` body is EXCLUDED — its imports
    belong to that function, not to the enclosing loop body (and the enclosing
    scan resolves their calls against the enclosing scope).
    """
    aliases: dict[str, str] = {}

    def walk(current: ast.AST) -> None:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef)):
                continue
            if isinstance(child, ast.ImportFrom):
                for alias in child.names:
                    if alias.asname:
                        aliases[alias.asname] = alias.name
            walk(child)

    walk(node)
    return aliases


def _unoffloaded_calls(node: ast.AST,
                       module_aliases: dict[str, str] | None = None,
                       boundaries: frozenset[str] | None = None,
                       descend_nested: frozenset[str] | set[str] = frozenset(),
                       ) -> list[tuple[str, ast.Call]]:
    """Every ``ast.Call`` in ``node``'s OWN body that is not itself an offload
    boundary and is not nested inside one, as ``(resolved_callee, call)``.

    The callee name is RESOLVED through ``from ... import X as Y`` aliases
    (module-level, and at ANY depth of the body — a block-local import included,
    excluding nested def bodies), so ``_sb_memberships(...)`` (an alias of
    ``user_memberships``) is seen for what it is — an alias is exactly how the
    session lane smuggles one of these calls past a naive name match.

    Nested ``def``/``async def``/``class`` bodies are skipped: a blocking call
    in a nested function belongs to that function's own declared residual entry
    (and the pre-existing #2988 pin covers the probe case deliberately). EXCEPT
    a LOCAL function has no residual entry, so ``descend_nested`` names the
    nested defs that ARE invoked on the loop (the #4455 / #4625 rule, shared
    with Guard B) — their bodies are scanned as part of THIS body, which is
    the entry a residual declares (#4625 review F1).
    """
    aliases = dict(module_aliases or {})
    aliases.update(_body_import_aliases(node))

    def resolved(func: ast.expr) -> str | None:
        name = _callee_name(func)
        if name is None:
            return None
        return aliases.get(name, name)

    found: list[tuple[str, ast.Call]] = []
    boundary_names = boundaries or OFFLOAD_BOUNDARY_CALLEES

    def is_offloaded_callable(arg: ast.expr) -> bool:
        """Whether ``arg`` is the callable handed to an offload boundary.

        A bare lambda/name, or the ``confine_context(lambda: ...)`` wrapper
        (#10612): it returns the wrapped callable and invokes nothing eagerly,
        so the body still runs on the worker. Any OTHER call argument is
        evaluated on the loop and must be scanned (#3498, #17984).
        """
        if isinstance(arg, (ast.Lambda, ast.Name)):
            return True
        return (
            isinstance(arg, ast.Call)
            and _callee_name(arg.func) == "confine_context"
            and len(arg.args) == 1
            and not arg.keywords
            and isinstance(arg.args[0], (ast.Lambda, ast.Name))
        )

    def visit(current: ast.AST) -> None:
        if isinstance(current, ast.Call):
            if _callee_name(current.func) in boundary_names:
                # The CALLABLE argument runs on the worker — skip it. Every
                # OTHER argument is evaluated EAGERLY on the loop, so it must
                # still be scanned (#3498 review): a
                # ``_cp_offload(user_memberships(cp, uid))`` call (a Call, not
                # a Lambda/Name) would otherwise hide an on-loop call.
                for idx, arg in enumerate(current.args):
                    if idx == 0 and is_offloaded_callable(arg):
                        continue
                    visit(arg)
                for kw in current.keywords:
                    # The callable may be passed by KEYWORD (``fn=``/``func=``)
                    # — it still runs on the worker, so skip it the same way.
                    if kw.arg in ("fn", "func") and is_offloaded_callable(
                            kw.value):
                        continue
                    visit(kw.value)
                return
            name = resolved(current.func)
            if name is not None:
                found.append((name, current))
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if getattr(child, "name", None) in descend_nested:
                    for stmt in child.body:
                        visit(stmt)
                continue
            visit(child)

    for stmt in getattr(node, "body", []):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if getattr(stmt, "name", None) in descend_nested:
                for inner in stmt.body:
                    visit(inner)
            continue
        visit(stmt)
    return found


def _on_loop_nested_names(node: ast.AST) -> set[str]:
    """Nested defs of ``node`` that are INVOKED on the loop (not merely
    reference-passed to an offload boundary) — Guard B's rule, shared.

    The boundaries are ``_ONBOARDING_OFFLOAD_BOUNDARIES`` (the superset this
    scan honours): a nested def handed to ``_run_off_loop`` / ``_graph_offload``
    etc. runs in the worker and must stay out of the scan.
    """
    nested_names = {
        sub.name
        for sub in ast.walk(node)
        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
        and sub is not node
    }
    return _nested_defs_invoked_on_loop(
        node, nested_names, _ONBOARDING_OFFLOAD_BOUNDARIES)


#: The DIRECT method-form control-plane I/O surface. ``cp.query(...)`` resolves
#: to the callee name ``query`` — never a member of the derived
#: ``_supabase_control_blocking_names()`` universe, which holds module-level
#: FUNCTION names — so no guard, old or new, ever saw these sites (#4350
#: review). ``rpc`` / ``rpc_value`` are the same class.
#:
#: ``query_with_total`` (#2853) joined the set the same way: `_iter_registered_orgs`
#: calls it from a SYNC `def`, so it was invisible as an on-loop hazard. What
#: membership covers is a DIRECT call lexically inside an `async def` — the walk
#: is an AST name match, so a call in a NESTED `def` that is handed to an offload
#: boundary (as the `oauth_clients` count endpoint does) stays invisible here.
#: That site is pinned BEHAVIOURALLY instead
#: (`tests/test_oauth_clients_count_2853.py::test_the_read_runs_off_the_event_loop`),
#: not by this guard — do not read membership as coverage of it.
_CP_METHOD_NAMES = frozenset({"query", "rpc", "rpc_value", "query_with_total"})

#: The receiver convention this detector recognises, and NOTHING else. ``cp`` is
#: the module's own binding for ``get_control_plane()`` at nearly every
#: control-plane call site; a call through ``get_control_plane()`` directly is
#: matched too. A receiver that could be the DATA-plane SDK (``sdk.g.query`` /
#: ``reg.query`` / ``db.query`` — #3086's lane) is deliberately not matched, so
#: an unrecognised receiver is SKIPPED.
#:
#: That makes this a HEURISTIC, not a proof, and it errs in BOTH directions:
#:   * UNDER-reports — a control-plane client bound to any other local name
#:     (``control = get_control_plane(); control.query(...)``) is invisible.
#:   * OVER-reports — the name ``cp`` is NOT always the control plane.
#:     ``backups_list`` binds ``cp = _control_plane_source()``, which returns a
#:     FalkorDB registry handle in registry mode, so a ``cp.query(...)`` there
#:     would be a DATA-plane call wrongly failing this guard. Latent today (no
#:     such call is on the loop); named here so the next reader does not trust
#:     the convention as universal.
_CP_RECEIVER_NAME = "cp"


def _is_control_plane_receiver(expr: ast.expr, aliases: dict[str, str]) -> bool:
    """True when ``expr`` is the control-plane client: the name ``cp``, or a
    call to ``get_control_plane()`` (through an alias, and the
    ``sc.get_control_plane()`` attribute form)."""
    if isinstance(expr, ast.Name):
        return expr.id == _CP_RECEIVER_NAME
    if isinstance(expr, ast.Call):
        func = expr.func
        if isinstance(func, ast.Name):
            return aliases.get(func.id, func.id) == "get_control_plane"
        if isinstance(func, ast.Attribute):
            return func.attr == "get_control_plane"
    return False


def _control_plane_method_calls(node: ast.AST,
                                module_aliases: dict[str, str] | None = None,
                                boundaries: frozenset[str] | None = None,
                                descend_nested: frozenset[str] | set[str] = frozenset(),
                                ) -> list[tuple[str, ast.Call]]:
    """On-loop DIRECT method-form control-plane I/O in ``node``'s own body.

    A ``cp.query(...)`` is recorded by ``_unoffloaded_calls`` as the callee name
    ``query``, which is never in the derived FUNCTION-name universe — so the
    method form needs its own receiver-sensitive detector (FIX E). The scan
    honours the same offload boundaries as the name scan, so an offloaded call
    (``await _cp_offload(lambda: cp.query(...))``) is not reported.
    """
    aliases = dict(module_aliases or {})
    aliases.update(_body_import_aliases(node))
    hits: list[tuple[str, ast.Call]] = []
    for name, call in _unoffloaded_calls(
            node, aliases, boundaries, descend_nested):
        if name not in _CP_METHOD_NAMES:
            continue
        if not isinstance(call.func, ast.Attribute):
            continue
        if _is_control_plane_receiver(call.func.value, aliases):
            hits.append((name, call))
    return hits


def _async_bodies(tree: ast.AST):
    """Every async function/method — Starlette middleware ``dispatch`` included."""
    return [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)]


def test_no_async_body_builds_a_synchronous_httpx_client():
    """A DIRECT ``httpx.Client(...)`` construction inside a coroutine.

    This catches only that shape — a client built in a sync helper (as
    ``_track_analytics_event`` and ``_github_repos_count`` do) is covered by
    the derived name guard above, not here."""
    tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(tree)
    offenders = [
        (node.name, call.lineno)
        for node in _async_bodies(tree)
        for _name, call in _unoffloaded_calls(node, aliases)
        if isinstance(call.func, ast.Attribute)
        and call.func.attr == "Client"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "httpx"
    ]
    assert not offenders, (
        f"async body constructs a synchronous httpx.Client at {offenders} — "
        "that runs blocking I/O on the event loop (#3498)"
    )


def test_routed_seam_helper_names_still_exist():
    """A rename or deletion must fail HERE, not silently vacate the pin."""
    defined = {
        n.name
        for path in (SUPABASE_CONTROL, HOSTED_API)
        for n in ast.walk(ast.parse(path.read_text()))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    missing = (_A1_CONFIRMED_SEAMS | _ROUTED_SESSION_SEAMS) - defined
    assert not missing, (
        f"the routed seam sets name {sorted(missing)}, which no longer "
        "exist — a rename must update the set, or the pin silently "
        "guards nothing"
    )


def _supabase_control_blocking_names() -> set[str]:
    """Module-level ``supabase_control`` functions that transitively reach the
    synchronous HTTP client (``cp.query`` / ``cp.rpc`` / ``cp.rpc_value``).

    This is the DYNAMIC half of the pin: a new helper enters this set
    automatically, so a new on-loop call site cannot hide behind a name that
    was simply never added to a hand-written list.
    """
    tree = ast.parse(SUPABASE_CONTROL.read_text())
    fns = {n.name: n for n in tree.body
           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    blocking: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, fn in fns.items():
            if name in blocking:
                continue
            calls: set[str | None] = set()
            for stmt in fn.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                calls |= {_callee_name(c.func) for c in ast.walk(stmt)
                          if isinstance(c, ast.Call)}
            if (calls & blocking) or (calls & {"query", "rpc", "rpc_value"}):
                blocking.add(name)
                changed = True
    return blocking


def _hosted_api_defined_seam_names() -> set[str]:
    """Seam helpers DEFINED IN ``hosted_api.py``.

    ``_supabase_control_blocking_names()`` walks ``supabase_control.py`` alone,
    so a blocking helper defined HERE can never enter the derived universe —
    ``_github_repos_count`` / ``_track_analytics_event`` (a direct blocking
    ``httpx.Client``) and ``_org_node_sync_limits`` / ``_resolve_signup_token``
    (which reach ``org_by_id`` / ``resolve_signup_token``). Without this, the
    guard classifies a fresh on-loop call to one of them as non-blocking — the
    4-name regression the inventory's deletion introduced (#4350 review).
    Derived from the seam sets + the definition site, not a second hand list.
    """
    defined = {
        n.name
        for n in ast.walk(ast.parse(HOSTED_API.read_text()))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    return set(_A1_CONFIRMED_SEAMS | _ROUTED_SESSION_SEAMS) & defined


def _org_mint_lock_ranges(tree: ast.AST) -> list[tuple[int, int]]:
    """The line ranges covered by every bounded mint-lock scope in the file.

    There are several such sites in the file (the session lane and the registry
    lane); a residual call site must fall inside ONE of them. This is the
    mechanism that turns the residual from a declaration into a property of the
    code.

    ⛔ BOTH SPELLING AND STATEMENT TYPE ARE PINNED (2026-10-19). The scope entry
    is ``_org_mint_lock_bounded`` and the scope is an ``async with``: a lane that
    reverts to a bare ``with _org_mint_lock(tid):`` gets an UNBOUNDED acquire on
    the event loop, which is the defect a whole CI shard died of. So the bare
    name is deliberately NOT in the set below (it would silently exempt the
    body of exactly that regression), and the walk covers ``ast.AsyncWith`` as
    well as ``ast.With``.
    """
    ranges: list[tuple[int, int]] = []
    for sub in ast.walk(tree):
        if not isinstance(sub, (ast.With, ast.AsyncWith)):
            continue
        if not any(
            isinstance(item.context_expr, ast.Call)
            and _callee_name(item.context_expr.func) in _MINT_LOCK_SCOPE_ENTRIES
            for item in sub.items
        ):
            continue
        ranges.append((
            min(stmt.lineno for stmt in sub.body),
            max(stmt.end_lineno or stmt.lineno for stmt in sub.body),
        ))
    return ranges


#: The names that OPEN the per-org mint critical section in hosted_api.py.
#: ONLY the bounded, fail-closed scope entry belongs here. `_org_mint_lock` —
#: the raw lock object — must never appear: a `with _org_mint_lock(tid):` is the
#: unbounded-on-the-loop regression, and listing it here would exempt its body
#: from the guard instead of flagging it (pinned by
#: `test_no_bare_mint_lock_scope_entry`).
_MINT_LOCK_SCOPE_ENTRIES = frozenset({"_org_mint_lock_bounded"})


def _bounded_lock_impl_lines(tree: ast.AST) -> tuple[int, int]:
    """The line range of `_org_mint_lock_bounded` itself.

    It is the ONE place allowed to bind the raw lock and call `.acquire()` on
    the binding — that IS the bounded implementation. Everything else in the
    module must enter through it.
    """
    for node in ast.walk(tree):
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "_org_mint_lock_bounded"):
            return node.lineno, node.end_lineno or node.lineno
    return (0, -1)


def _bare_mint_lock_scopes(tree: ast.AST) -> list[int]:
    """Line numbers of any scope entered through the RAW lock object.

    THREE spellings, because the second and third restore exactly the same
    unbounded acquire while looking like a tidy refactor:
      1. `with _org_mint_lock(tid):` / `async with ...`
      2. `lock = _org_mint_lock(tid)` then `with lock:` / `async with lock:`
      3. `lock = _org_mint_lock(tid)` then `lock.acquire(...)`

    The alias is resolved PER ENCLOSING FUNCTION, not file-wide: `lock` is an
    extremely common local name (the rate limiter and the commit-lock both bind
    one), so a file-wide alias set reports five innocent `with lock:` sites.
    """
    lo, hi = _bounded_lock_impl_lines(tree)
    funcs = [(n.lineno, n.end_lineno or n.lineno)
             for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    alias_at: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            value, targets = node.value, [node.target]
        else:
            continue
        if (isinstance(value, ast.Call)
                and _callee_name(value.func) == "_org_mint_lock"):
            alias_at += [(node.lineno, t.id) for t in targets
                         if isinstance(t, ast.Name)]

    def _aliases_for(lineno: int) -> set[str]:
        enclosing = [(fhi - flo, flo, fhi) for flo, fhi in funcs
                     if flo <= lineno <= fhi]
        if not enclosing:
            return set()
        _, flo, fhi = min(enclosing)
        return {name for line, name in alias_at if flo <= line <= fhi}

    bad: list[int] = []
    for sub in ast.walk(tree):
        lineno = getattr(sub, "lineno", -1)
        if lo <= lineno <= hi:
            continue
        if isinstance(sub, (ast.With, ast.AsyncWith)):
            aliases = _aliases_for(lineno)
            for item in sub.items:
                expr = item.context_expr
                raw_call = (isinstance(expr, ast.Call)
                            and _callee_name(expr.func) == "_org_mint_lock")
                raw_alias = (isinstance(expr, ast.Name)
                             and expr.id in aliases)
                if raw_call or raw_alias:
                    bad.append(lineno)
        elif (isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "acquire"
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id in _aliases_for(lineno)):
            bad.append(lineno)
    return sorted(set(bad))


def test_no_bare_mint_lock_scope_entry():
    """The mint lock is entered ONLY through the bounded, off-loop scope entry.

    Mutation: change either lane back to `with _org_mint_lock(tid):` and this
    fails. That is the regression the 2026-10-19 incident was made of — an
    unbounded `acquire()` whose waiter is the event loop, which cost a CI shard
    its whole 20m watchdog. The behavioural guard for it is
    `test_session_key_http.py::test_held_team_lock_refuses_the_mint_instead_of_hanging`;
    this is the static one that also covers the Supabase lane.
    """
    tree = ast.parse(HOSTED_API.read_text())
    bare = _bare_mint_lock_scopes(tree)
    assert not bare, (
        f"bare `with _org_mint_lock(...)` scope entry at line(s) {bare} in "
        "hosted_api.py — that is an UNBOUNDED acquire on the event loop. Use "
        "`async with _org_mint_lock_bounded(tid):` (#ciwatch)")
    # And the bounded entry must actually be used, so a rename cannot satisfy
    # this test by having no lock scope at all.
    assert _org_mint_lock_ranges(tree), (
        "no bounded mint-lock scope found in hosted_api.py — every exemption "
        f"below would pass vacuously. Names looked for: "
        f"{sorted(_MINT_LOCK_SCOPE_ENTRIES)}")


def test_no_on_loop_control_plane_helper_calls():
    """The design's "fail on the NEXT call site" guard.

    The helper set is DERIVED (``_supabase_control_blocking_names`` walks
    ``supabase_control``'s call graph), unioned with the seam helpers DEFINED IN
    ``hosted_api.py`` that the derivation structurally cannot see, so a new
    helper needs no list update. An un-offloaded direct call from an async body
    to any of them is a regression unless its site is MECHANICALLY inside a
    ``with _org_mint_lock(...):`` section. The residual is asserted in BOTH
    directions, so it can neither hide a new pair nor outlive the pair it names.

    Two call classes are scanned: the derived helper NAMES, and DIRECT
    method-form control-plane I/O (``cp.query`` / ``cp.rpc`` / ``cp.rpc_value``)
    — the latter resolves to the callee name ``query``, which is never in a
    FUNCTION-name universe, so no guard ever saw those sites (FIX E).
    """
    blocking = _supabase_control_blocking_names()
    assert len(blocking) > 50, (
        f"the blocking-helper derivation saw only {len(blocking)} functions — "
        "it is not seeing supabase_control's HTTP surface"
    )
    # The derivation reads supabase_control.py ALONE, so union in the
    # hosted_api-defined helpers it structurally cannot see.
    #
    # NOTE THE SCOPE HONESTLY — this is NOT a general net. It restores coverage
    # for the helpers NAMED in the two seam sets below, and for nothing else. A
    # blocking helper defined in hosted_api.py and absent from those sets is
    # still outside the universe, and a fresh on-loop call to it is still
    # unflagged. Demonstrated by mutation in review: an on-loop
    # `_ensure_graph_exists(...)`, and a brand-new SYNC hosted helper doing
    # `cp.query`, both pass this guard. (An ASYNC hosted helper doing
    # `cp.query` IS caught — its own body is scanned as an async body. The
    # residual class is precisely the sync-helper one.) Widening the derivation
    # to the hosted_api call graph is a separate change
    # with its own review, not something to imply here.
    blocking |= _hosted_api_defined_seam_names()
    # (``>=`` is the ruff-SIM300 form of ``_A1_CONFIRMED_SEAMS |
    # _ROUTED_SESSION_SEAMS <= blocking`` — the same subset relation.)
    assert blocking >= _A1_CONFIRMED_SEAMS | _ROUTED_SESSION_SEAMS, (
        "the seam sets name helpers the derivation does not see — they are "
        "defined in hosted_api.py, not supabase_control.py, so they are outside "
        "the derived universe and a fresh on-loop call to one would go unflagged")
    tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(tree)
    helper_sites: list[tuple[str, str, int]] = []
    cp_io_sites: list[tuple[str, str, int]] = []
    for node in _async_bodies(tree):
        descend = _on_loop_nested_names(node)
        for name, call in _unoffloaded_calls(
                node, aliases, descend_nested=descend):
            if name in blocking:
                helper_sites.append((node.name, name, call.lineno))
        for name, call in _control_plane_method_calls(
                node, aliases, descend_nested=descend):
            cp_io_sites.append((node.name, name, call.lineno))
    offenders = {(fn, name) for fn, name, _line in helper_sites}
    new = offenders - _ORG_MINT_LOCK_RESIDUAL
    assert not new, (
        "on-loop control-plane call(s) in async body (function, callee): "
        f"{sorted(new)} — route them through _cp_offload / _graph_offload, or "
        "declare the site in _ORG_MINT_LOCK_RESIDUAL with a reason (#4350)")
    assert offenders >= _ORG_MINT_LOCK_RESIDUAL, (
        "a declared in-lock residual site no longer exists — delete its entry")
    # The exemption, PROVEN PER CALL SITE: every offender line must fall inside
    # a ``with _org_mint_lock(...):`` body. A direct ``cp.query`` inside the lock
    # needs no list entry — the same no-await invariant justifies it, and this
    # check proves the site is in it; outside, it fails regardless of spelling.
    lock_ranges = _org_mint_lock_ranges(tree)
    # Fail CLOSED on an empty universe. This is NOT the guard's only failure mode
    # (an emptied range list still reddens it while the residual set is
    # non-empty, because the residual site then counts as `outside`) — it is the
    # cheap assertion that keeps the NEXT narrowing of this guard honest.
    assert lock_ranges, (
        "no bounded mint-lock scope found in hosted_api.py — the line-range "
        "exemption below would pass vacuously. Scope-entry names looked for: "
        f"{sorted(_MINT_LOCK_SCOPE_ENTRIES)}")
    outside = sorted(
        (fn, name, line)
        for fn, name, line in helper_sites + cp_io_sites
        if not any(start <= line <= end for start, end in lock_ranges)
    )
    assert not outside, (
        "on-loop control-plane call(s) OUTSIDE `with _org_mint_lock(...)` "
        f"(function, callee, line): {outside} — the mint-lock exemption is "
        "mechanical, so a call outside the lock fails whatever its spelling "
        "(#4350)")


def test_routed_seam_helpers_stay_off_loop():
    """The routed seam helpers must not come back onto the loop.

    ``on_loop`` is computed from EVERY direct call in an async body — with NO
    ``name in blocking`` pre-filter. Filtering first made the intersection
    structurally vacuous for a seam helper the derivation cannot see (exactly
    the four ``hosted_api``-defined ones), so the test could never fail for the
    names it exists to protect (#4350 review). The floor keeps the pin from
    shrinking to nothing.
    """
    assert _A1_CONFIRMED_SEAMS and _ROUTED_SESSION_SEAMS, (
        "a routed-seam set was emptied — its helpers lost their regression guard")
    tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(tree)
    on_loop = {
        name
        for node in _async_bodies(tree)
        for name, _call in _unoffloaded_calls(
            node, aliases, descend_nested=_on_loop_nested_names(node))
    }
    leaked = (_A1_CONFIRMED_SEAMS | _ROUTED_SESSION_SEAMS) & on_loop
    assert not leaked, (f"a routed seam helper is back on the loop: {sorted(leaked)}")


#: Names used ONLY by the detector self-tests below, so they can filter the
#: detector's output on synthetic sources. NOT a policy list — nothing else
#: reads it.
_DETECTOR_FIXTURE_NAMES = frozenset({"user_memberships", "_track_analytics_event"})


def test_detector_flags_a_bare_name_call_and_ignores_an_offloaded_one():
    """Self-test of the detector (a pin that can never fail is not a pin).

    The first call is the exact #3498 shape the attribute-based guard missed;
    the second is the same helper behind the offload seam; the third is the
    SAME call under a ``from ... import ... as`` alias — the session lane's
    ``user_memberships as _sb_memberships``.
    """
    src = (
        "from tortoise.supabase_control import user_memberships as _sb\n"
        "async def handler():\n"
        "    rows = user_memberships(cp, uid)\n"
        "    more = await _cp_offload(lambda: user_memberships(cp, uid))\n"
        "    alias = _sb(cp, uid)\n"
    )
    node = ast.parse(src).body[1]
    aliases = _module_aliases(ast.parse(src))
    hits = [
        (call.lineno, name)
        for name, call in _unoffloaded_calls(node, aliases)
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == [(3, "user_memberships"), (5, "user_memberships")], (
        f"detector must flag the un-offloaded bare-Name AND aliased calls, got {hits}"
    )


def test_detector_scans_a_middleware_dispatch_body():
    """The scan must cover a middleware body — the issue's other stated
    gap in the #2988 pin."""
    src = (
        "class M:\n"
        "    async def dispatch(self, request, call_next):\n"
        "        _track_analytics_event('', 'x')\n"
        "        return await call_next(request)\n"
    )
    bodies = _async_bodies(ast.parse(src))
    assert [b.name for b in bodies] == ["dispatch"]
    hits = [
        name
        for name, _call in _unoffloaded_calls(bodies[0])
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == ["_track_analytics_event"]


def test_detector_flags_an_eagerly_evaluated_boundary_argument():
    """A boundary call whose callable argument is NOT a lambda/name reference
    evaluates that argument on the loop — the detector must still see it."""
    src = (
        "async def handler():\n"
        "    rows = await _cp_offload(user_memberships(cp, uid), op='x')\n"
    )
    node = ast.parse(src).body[0]
    hits = [
        (call.lineno, name)
        for name, call in _unoffloaded_calls(node)
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == [(2, "user_memberships")]


def test_detector_ignores_a_keyword_callable_argument():
    """``fn=lambda: user_memberships(...)`` runs on the worker — the callable
    slot is skipped whether positional or keyword."""
    src = (
        "async def handler():\n"
        "    await _cp_offload(fn=lambda: user_memberships(cp, uid), op='x')\n"
    )
    node = ast.parse(src).body[0]
    hits = [
        name
        for name, _call in _unoffloaded_calls(node)
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == []


def test_detector_ignores_a_confine_context_wrapped_callable_argument():
    """``_monitoring.confine_context(lambda: ...)`` returns the wrapped
    callable without running it; handed to an offload boundary it executes on
    the worker, so its body is not on-loop work (#17984). A confine_context
    call whose argument is an EAGER call is still scanned."""
    offloaded = (
        "async def handler():\n"
        "    await monitoring.run_control_plane_call(\n"
        "        _monitoring.confine_context(lambda: user_memberships(cp, uid)),\n"
        "        op='x')\n"
    )
    node = ast.parse(offloaded).body[0]
    hits = [
        name
        for name, _call in _unoffloaded_calls(node)
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == [], (
        f"confine_context-wrapped callable runs on the worker, got {hits}")

    eager = (
        "async def handler():\n"
        "    await _cp_offload(\n"
        "        _monitoring.confine_context(user_memberships(cp, uid)))\n"
    )
    eager_node = ast.parse(eager).body[0]
    eager_hits = [
        name
        for name, _call in _unoffloaded_calls(eager_node)
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert eager_hits == ["user_memberships"], (
        "an eagerly evaluated confine_context argument must still be scanned, "
        f"got {eager_hits}")


def test_detector_resolves_an_alias_imported_inside_a_block():
    """FIX C1: a ``from ... import X as Y`` nested inside an ``if``/``try`` is
    still an alias of X — not an opaque ``Y`` the name guard cannot classify."""
    src = (
        "async def handler():\n"
        "    if True:\n"
        "        from tortoise.supabase_control import user_memberships as _sb\n"
        "    rows = _sb(cp, uid)\n"
    )
    node = ast.parse(src).body[0]
    hits = [
        (call.lineno, name)
        for name, call in _unoffloaded_calls(node)
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == [(4, "user_memberships")], (
        f"a block-local import alias must resolve to its original name, got {hits}"
    )


def test_detector_descends_into_an_on_loop_nested_def():
    """FIX C2: a nested sync def INVOKED on the loop runs there, so its body is
    scanned as part of the enclosing async body (the shared #4455 / #4625 rule)."""
    src = (
        "async def handler():\n"
        "    def _inner():\n"
        "        return user_memberships(cp, uid)\n"
        "    return _inner()\n"
    )
    node = ast.parse(src).body[0]
    hits = [
        name
        for name, _call in _unoffloaded_calls(
            node, descend_nested=_on_loop_nested_names(node))
        if name in _DETECTOR_FIXTURE_NAMES
    ]
    assert hits == ["user_memberships"], (
        f"a nested def invoked on the loop must be descended into, got {hits}"
    )


def test_the_fail_open_offload_boundary_is_classified_as_an_offload():
    """``_run_off_loop_fail_open`` runs its callable in the capture pool, so the
    #4625 census must classify it as an offload boundary.

    It is ``_run_off_loop``'s fail-open twin — same dedicated executor, same
    positional-only callable at index 0 — and the capture route hands it
    worker-side callables (``_session_alive``, ``_sweep_orphaned_writes``,
    ``_capture_ep_pass``) at five sites. Without the name in
    ``_ONBOARDING_OFFLOAD_BOUNDARIES`` the census records a module-level helper
    passed to it as ON-LOOP work, so the next
    ``_run_off_loop_fail_open(_update_onboarding_state, …)`` is reported as an
    inline blocking call and the guard reds on a correctly offloaded site.

    No current callable separates the two classifications (all are nested
    ``def``s, which the census never credits by name; measured on the tree at
    ``2a6a7bed36``: 39 inline hits either way), so this row is the only
    falsifier. It asserts on the DETECTOR, not on the frozenset literal: drop
    the name, or break the callable-position rule, and it reds.
    """
    src = (
        "async def handler():\n"
        "    return await _run_off_loop_fail_open(_update_onboarding_state, proj, org)\n"
    )
    assert "_update_onboarding_state" in _offloaded_callable_names(ast.parse(src)), (
        "a callable handed to _run_off_loop_fail_open runs in the capture pool — "
        "the census must not treat it (or the calls inside it) as on-loop work"
    )


def test_detector_flags_direct_control_plane_method_io():
    """FIX E self-test: the receiver-sensitive method-form detector.

    One FLAGGED (``cp.query``), one OFFLOADED (the same call inside the offload
    seam's lambda), one on a NON-control-plane receiver (``db.query`` — the
    data-plane SDK, #3086's lane), plus the ``get_control_plane()`` receiver and
    the ``rpc_value`` member.
    """
    src = (
        "async def handler():\n"
        "    rows = cp.query('api_keys')\n"
        "    ok = await _cp_offload(lambda: get_control_plane().query('api_keys'))\n"
        "    other = db.query('RETURN 1')\n"
        "    res = get_control_plane().rpc_value('f', {'p': 1})\n"
    )
    node = ast.parse(src).body[0]
    hits = [
        (call.lineno, name)
        for name, call in _control_plane_method_calls(node)
    ]
    assert hits == [(2, "query"), (5, "rpc_value")], (
        "the method-form detector must flag an un-offloaded ``cp.query`` and "
        "``get_control_plane().rpc_value``, and must NOT flag the offloaded "
        f"call or a non-control-plane receiver (``db.query``); got {hits}"
    )


def test_session_pinned_org_is_a_pure_predicate():
    """The #3498 regression shape was a SYNC helper that read the control
    plane lazily (``_session_pinned_org``'s old ``user_memberships`` call).
    The name-based scan walks async bodies, so pin that removed shape
    directly: the helper must not import or call a control-plane seam."""
    tree = ast.parse(HOSTED_API.read_text())
    node = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_session_pinned_org"
    )
    imported = {
        alias.name
        for imp in ast.walk(node)
        if isinstance(imp, ast.ImportFrom)
        for alias in imp.names
    }
    called = {
        _callee_name(c.func)
        for c in ast.walk(node)
        if isinstance(c, ast.Call)
    }
    offenders = (imported | called) & _supabase_control_blocking_names()
    assert not offenders, (
        f"_session_pinned_org references control-plane helper(s) {sorted(offenders)} "
        "— it must stay a pure in-memory predicate (the #3498 lazy-read regression)"
    )


# ── #4625: hosted-helper indirection + the mcp_server.py blind spot ─────────
#
# Two blind spots let #4625's read legs regrow while every existing guard stayed
# green:
#
#  1. The #3498 guard's blocking set
#     (``_supabase_control_blocking_names``) is derived from
#     ``supabase_control.py`` ALONE. A blocking helper DEFINED IN
#     ``hosted_api.py`` (``_get_onboarding_state`` -> ``org_onboarding_state``,
#     ``_get_onboarding_projection``, ``_update_onboarding_state``,
#     ``_session_recording_allowed``, ...) can never enter that set — the scan
#     SEES the call and classifies it as non-blocking.
#
#  2. Neither this file nor ``test_read_routes_loop_responsiveness.py`` reads
#     ``tortoise/mcp_server.py`` at all, so the MCP onboarding surface was
#     unguarded.
#
# The companion below closes both, and it is per-CALLEE (not per-body): the
# bodies it flags (``_capture_session_impl``, ``patch_onboarding_state``, ...)
# are already declared residuals of the sibling graph-seam pin, so a body-level
# assertion could not see a FIXED leg regress inside one of them.
#
# SYNC MCP TOOLS ARE DELIBERATELY OUT OF THIS SCAN — and that is a verified
# fact, not an omission (the #4625 work order §4(b) claimed the opposite).
# ``mcp_server`` registers every tool through ``FunctionTool.from_function``
# with NO ``run_in_thread`` argument; the installed `fastmcp` defaults it to
# **True** and ``FunctionTool._execute`` dispatches a sync tool body via
# ``anyio.to_thread.run_sync`` (``fastmcp/tools/function_tool.py`` — the work
# order instead read the *bundled* ``mcp/server/fastmcp`` copy, which is not the
# package this repo imports). So the sync onboarding tools already run OFF the
# loop by dispatch; only ASYNC ``mcp_server`` bodies are scanned here, and
# ``test_sync_mcp_tools_stay_off_loop`` pins the dispatch assumption so an
# upstream default change fails loudly instead of silently re-opening the hole.

MCP_SERVER = REPO / "tortoise" / "mcp_server.py"

#: ``hosted_api``-defined onboarding/capture helpers that reach blocking
#: control-plane (PostgREST via ``SupabaseControlPlane``) or FalkorDB I/O. Hand
#: curated, unlike the derived #3498 guard — the graph/PostgREST leaves are
#: ``org_onboarding_state`` / ``_registry_existing_graphs`` / ``_get_proj``.
#: ``test_onboarding_helper_names_still_exist`` asserts every name resolves, so
#: a rename must update this set rather than silently vacate the pin.
_ONBOARDING_BLOCKING_HELPERS = frozenset({
    "_get_onboarding_state",       # teams.onboarding_state (PostgREST) / Team node
    "_get_onboarding_projection",  # the merged jsonb + graph projection
    "_update_onboarding_state",    # READ side (the WRITE path is the residual below)
    "_clear_github_credentials",   # #4946: the disconnect credential clear (sync seam write)
    "_org_email",                  # teams.email (PostgREST)
    "_session_recording_allowed",  # #4625 leg 12 — now off-loop
    "_graph_recording_override",   # per-graph recording override (graph read)
    "_org_proj",                   # opens the org graph
    "_open_org_graph_sdk",         # opens the org graph
    "_graph_available",            # graph-exists probe
    "_write_org_email",            # the org-email PATCH
    # #3514 review P2: the coming-soon demand read — a sync PostgREST GET plus
    # an unbounded local JSONL read, reached by four async handlers. It is
    # routed off-loop by ``_demand_store_rows_off_loop``; this entry makes the
    # NEXT inline call site fail the #4625 guard instead of stalling the loop.
    "_demand_store_rows",
    # #13722 Part B: long-tail sync control-plane / GoTrue / GitHub / Stripe
    # helpers reached from async routes — each must be called through its
    # off-loop wrapper, never inline.
    "_github_credentials",
    "_store_github_org",
    "_identity_admin_user",
    "_supabase_admin_create_user",
    "_gotrue_admin_get_user",
    "_gotrue_admin_mint_session",
    "_org_id_for_stripe_customer",
    "_org_is_anon",
    "_adoption_signal",
})

#: The off-loop wrappers that ARE the seam for those helpers — a call through
#: one of these is the fix, and the helper call itself lives inside the
#: wrapper's ``_graph_offload`` boundary.
_ONBOARDING_OFFLOAD_WRAPPERS = frozenset({
    "_get_onboarding_projection_off_loop",
    "_session_recording_allowed_off_loop",
    "_data_sdk_offloaded",
})

#: Offload boundaries this scan must honour — a superset of
#: ``OFFLOAD_BOUNDARY_CALLEES`` adding the data-plane / pool wrappers (#3773)
#: that the #3498 scan did not need.
#:
#: ``_run_off_loop_fail_open`` (#14086) is the fail-open TWIN of
#: ``_run_off_loop``: same seam, same dedicated ``_CAPTURE_EXECUTOR``, same
#: callable-at-index-0 shape (``fn`` is positional-only), differing only in that
#: a broken pool yields ``_DISPATCH_FAILED`` instead of raising. The capture
#: route hands it worker-side callables at five sites (``_session_alive``,
#: ``_sweep_orphaned_writes``, ``_capture_ep_pass``). Leaving the name out is not
#: a false negative today — every one of those is a nested ``def``, so the census
#: never credits offloaded work BY NAME for them (measured at ``2a6a7bed36``: 39
#: inline hits with and without the name, identical) — but it makes the NEXT
#: ``_run_off_loop_fail_open(_update_onboarding_state, …)`` read as an INLINE
#: blocking call, i.e. a red on a site that is correctly offloaded. The pin below
#: (``test_the_fail_open_offload_boundary_is_classified_as_an_offload``) is what
#: keeps the classification, and it asserts on the DETECTOR rather than on this
#: literal so a broken callable-position rule reds it too.
_ONBOARDING_OFFLOAD_BOUNDARIES = OFFLOAD_BOUNDARY_CALLEES | frozenset({
    "_run_off_loop", "_submit_off_loop", "_run_with_close", "_run_dream_on_pool",
    # fail-open twin of ``_run_off_loop`` — same pool, same callable position.
    "_run_off_loop_fail_open",
})

#: Functions reachable ON the loop that STILL call an
#: ``_ONBOARDING_BLOCKING_HELPERS`` member inline. This is the DECLARED,
#: reviewed residual of #4625 — every entry is either the WRITE path (which
#: needs a bounded-mutation design: a bounded ``wait_for`` abandons a worker
#: mid-write, CPython #87185 / #2863) or a read site not in this unit's scope.
#: The three FIXED read legs are asserted per-CALLEE (leg 12 in
#: ``test_capture_session_recording_gate_is_offloaded`` here, leg 62 in
#: ``test_read_routes_loop_responsiveness.py::test_capture_session_leg62_probe_is_offloaded``,
#: and leg 72 by that same pin's ``_data_sdk == 0`` arm plus
#: ``test_capture_loop_responsiveness.py::test_capture_points_estimate_reads_off_the_event_loop``),
#: so this body-level set can never hide their regression. ``_capture_session_impl``
#: remains listed for its other reads and the WRITE path — not for leg 72, whose
#: ``count_org_usage`` callee is no longer called on the loop. Burn down under #4625.
_KNOWN_ONBOARDING_INLINE_RESIDUAL = frozenset({
    # #13722 Part B: the long-tail offload burned this set to EMPTY. Every
    # async route/helper now reaches its blocking seam through an off-loop
    # wrapper (`_graph_offload` / `_cp_offload` / `_oauth_offload` /
    # `_run_off_loop`), and the AST guard below fails on the next inline call.
    # Keep this set empty — re-introducing an entry requires a #4625 note.
})


def _offloaded_callable_names(tree: ast.AST) -> set[str]:
    """Module-level helper names handed to an offload boundary as a callable.

    Such a helper runs in a worker, so its own calls are NOT on the loop and
    must not enter the reachable-on-loop closure. The callable may be wrapped in
    ``functools.partial`` (the ``_run_with_close`` shape).
    """
    names: set[str] = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        if _callee_name(call.func) not in _ONBOARDING_OFFLOAD_BOUNDARIES:
            continue
        args = list(call.args)
        if _callee_name(call.func) == "run_in_executor":
            args = args[1:]  # arg 0 is the executor
        args += [kw.value for kw in call.keywords]
        for arg in args:
            if isinstance(arg, ast.Call) and _callee_name(arg.func) == "partial":
                for sub in arg.args:
                    if isinstance(sub, ast.Name):
                        names.add(sub.id)
            elif isinstance(arg, ast.Name):
                names.add(arg.id)
            elif isinstance(arg, ast.Attribute):
                names.add(arg.attr)
    return names


def _reachable_on_loop_functions(tree: ast.AST) -> dict[str, ast.AST]:
    """Module-level functions reachable ON the loop from ANY async body.

    A fixpoint over the call graph: an async body runs on the loop; a
    module-level function it calls INLINE (not through an offload boundary)
    runs there too, and so on. Sync helpers handed to an offload boundary as a
    callable are removed — they run in a worker. This is the sync-helper
    indirection the name-based scan would otherwise miss
    (``onboarding_seed`` -> ``_run_onboarding_seed`` -> ``_get_onboarding_projection``).
    """
    aliases = _module_aliases(tree)
    fns = {
        n.name: n for n in getattr(tree, "body", [])
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    on_loop = {name for name, n in fns.items()
               if isinstance(n, ast.AsyncFunctionDef)}
    changed = True
    while changed:
        changed = False
        for name in list(on_loop):
            node = fns.get(name)
            if node is None:
                continue
            for callee, _call in _unoffloaded_calls(
                    node, aliases, boundaries=_ONBOARDING_OFFLOAD_BOUNDARIES,
                    descend_nested=_on_loop_nested_names(node)):
                if callee in fns and callee not in on_loop:
                    on_loop.add(callee)
                    changed = True
    return {name: fns[name] for name in on_loop - _offloaded_callable_names(tree)}


def _onboarding_inline_calls() -> list[tuple[str, str, int, str]]:
    """``(source, body, line, callee)`` for inline calls to the blocking helpers.

    BOTH files are closed over the reachable-on-loop function set (async bodies
    + the sync helpers they reach), and each reachable body's INVOKED nested
    defs are scanned with it (#4625 review F1). ``mcp_server.py`` is closed over
    too (#4625 review F4): a module-level sync helper an async MCP body calls
    inline runs on the loop, so scanning async bodies alone was blind to it.
    The sync TOOLS stay out by construction — they are off-loop by fastmcp
    dispatch (``run_in_thread=True``, pinned by
    ``test_sync_mcp_tools_stay_off_loop``) and nothing reads them from an async
    body, so the closure never reaches them.
    """
    hits: list[tuple[str, str, int, str]] = []
    hosted_tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(hosted_tree)
    for name, node in _reachable_on_loop_functions(hosted_tree).items():
        for callee, call in _unoffloaded_calls(
                node, aliases, boundaries=_ONBOARDING_OFFLOAD_BOUNDARIES,
                descend_nested=_on_loop_nested_names(node)):
            if callee in _ONBOARDING_BLOCKING_HELPERS:
                hits.append((HOSTED_API.name, name, call.lineno, callee))
    mcp_tree = ast.parse(MCP_SERVER.read_text())
    mcp_aliases = _module_aliases(mcp_tree)
    for name, node in _reachable_on_loop_functions(mcp_tree).items():
        for callee, call in _unoffloaded_calls(
                node, mcp_aliases, boundaries=_ONBOARDING_OFFLOAD_BOUNDARIES,
                descend_nested=_on_loop_nested_names(node)):
            if callee in _ONBOARDING_BLOCKING_HELPERS:
                hits.append((MCP_SERVER.name, name, call.lineno, callee))
    return sorted(hits)


#: Synchronous module-level httpx methods (the async client path uses
#: ``httpx.AsyncClient`` and is NOT this class).
_SYNC_HTTPX_METHODS = frozenset({
    "get", "post", "put", "patch", "delete", "head", "request",
})


def _sync_httpx_inline_calls() -> list[tuple[str, int, str]]:
    """On-loop calls to sync ``httpx.<method>`` / ``_httpx.<method>``.

    #13722 Part B: the remaining GoTrue/OAuth/identity handlers used direct
    sync ``_httpx.delete`` / ``_httpx.post`` calls; those now live behind
    module-level sync helpers handed to an offload boundary, and a new inline
    call fails this guard.
    """
    tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(tree)
    hits: list[tuple[str, int, str]] = []
    for name, node in _reachable_on_loop_functions(tree).items():
        for _callee, call in _unoffloaded_calls(
                node, aliases, boundaries=_ONBOARDING_OFFLOAD_BOUNDARIES,
                descend_nested=_on_loop_nested_names(node)):
            func = call.func
            if (isinstance(func, ast.Attribute)
                    and func.attr in _SYNC_HTTPX_METHODS
                    and isinstance(func.value, ast.Name)
                    and func.value.id in ("httpx", "_httpx")):
                hits.append((name, call.lineno, f"{func.value.id}.{func.attr}"))
    return sorted(hits)


def test_async_routes_do_not_call_sync_httpx_inline():
    """#13722 Part B: no async route may call sync ``_httpx.*`` inline."""
    offenders = _sync_httpx_inline_calls()
    assert not offenders, (
        "on-loop sync httpx call(s) (function, line, call): "
        f"{offenders} — route them through an off-loop boundary "
        "(`_cp_offload` / `_oauth_offload` + `confine_context`)"
    )


def test_tail_blocking_seams_are_offloaded_or_declared():
    """#13722 Part B guard: the long-tail blocking seams must go through an
    off-loop wrapper from every reachable async body."""
    offenders = [
        hit for hit in _onboarding_inline_calls()
        if hit[3] in {
            "_github_credentials", "_store_github_org",
            "_identity_admin_user", "_supabase_admin_create_user",
            "_gotrue_admin_get_user", "_gotrue_admin_mint_session",
            "_org_id_for_stripe_customer", "_org_is_anon",
            "_adoption_signal",
        }
        and not (hit[0] == HOSTED_API.name
                 and hit[1] in _KNOWN_ONBOARDING_INLINE_RESIDUAL)
    ]
    assert not offenders, (
        "on-loop call(s) to a long-tail sync seam (source, function, line, "
        f"callee): {offenders} — route them through an off-loop wrapper"
    )


def test_onboarding_blocking_helpers_are_offloaded_or_declared():
    """#4625: a hosted-helper / ``mcp_server`` call may not run inline silently.

    Every inline (non-boundary) call to an ``_ONBOARDING_BLOCKING_HELPERS``
    member reachable on the loop must be either a routed off-load or a declared
    residual. A NEW site fails here — the "fail on the next call site" guard
    for the class the two existing pins could not see.
    """
    offenders = [
        hit for hit in _onboarding_inline_calls()
        if not (hit[0] == HOSTED_API.name
                and hit[1] in _KNOWN_ONBOARDING_INLINE_RESIDUAL)
    ]
    assert not offenders, (
        "on-loop call(s) to a blocking onboarding helper (source, function, "
        f"line, callee): {offenders} — route them through the off-loop wrapper "
        "(`_get_onboarding_projection_off_loop` / "
        "`_session_recording_allowed_off_loop` / `_data_sdk_offloaded`), or add "
        "the body to `_KNOWN_ONBOARDING_INLINE_RESIDUAL` with a #4625 reason"
    )


def test_onboarding_helper_names_still_exist():
    """A rename must fail HERE, not silently vacate the #4625 pin."""
    defined = {
        n.name
        for path in (HOSTED_API, MCP_SERVER)
        for n in ast.walk(ast.parse(path.read_text()))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    missing = sorted(_ONBOARDING_BLOCKING_HELPERS - defined)
    assert not missing, (
        f"the #4625 onboarding helper set names {missing}, which no longer "
        "exist — a rename must update the set, or the pin guards nothing"
    )


def test_onboarding_residual_names_still_exist():
    """A declared residual body that was renamed/deleted must fail here."""
    tree = ast.parse(HOSTED_API.read_text())
    defined = {n.name for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    ghosts = sorted(_KNOWN_ONBOARDING_INLINE_RESIDUAL - defined)
    assert not ghosts, (
        f"{ghosts} are declared #4625 onboarding residual but no longer "
        "defined in hosted_api.py"
    )


def test_capture_session_recording_gate_is_offloaded():
    """#4625 leg 12, asserted PER CALLEE inside the residual body.

    ``_capture_session_impl`` is itself a declared residual body (its WRITE
    path and remaining reads), so the body-level assertion above cannot see
    this leg regress. Leg 62 (the graph seam) is pinned the same way in
    ``test_read_routes_loop_responsiveness.py`` — that file owns the graph
    seams; this one owns the control-plane/onboarding helpers.
    """
    tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(tree)
    node = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef)
        and n.name == "_capture_session_impl"
    )
    callees = [
        name for name, _call in _unoffloaded_calls(
            node, aliases, boundaries=_ONBOARDING_OFFLOAD_BOUNDARIES)
    ]
    assert callees.count("_session_recording_allowed") == 0, (
        "#4625 leg 12 regressed: `_capture_session_impl` calls the blocking "
        "`_session_recording_allowed` inline — route it through "
        "`_session_recording_allowed_off_loop`"
    )


def test_onboarding_read_route_offloads_both_legs():
    """#4625 review F3: ``GET /v1/onboarding/state`` is a pure READ — both legs.

    The route's projection read rides ``_get_onboarding_projection_off_loop``
    and its email read rides ``asyncio.to_thread``. It is deliberately NOT in
    ``_KNOWN_ONBOARDING_INLINE_RESIDUAL``: that set is for WRITE paths (a
    bounded wait abandons a worker mid-write, CPython #87185), and this route
    writes nothing — so a regression here must fail, not hide behind a residual
    entry whose blanket reason covers a read.
    """
    tree = ast.parse(HOSTED_API.read_text())
    aliases = _module_aliases(tree)
    node = next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef)
                and n.name == "get_onboarding_state")
    callees = [
        name for name, _call in _unoffloaded_calls(
            node, aliases, boundaries=_ONBOARDING_OFFLOAD_BOUNDARIES)
    ]
    assert callees.count("_get_onboarding_projection_off_loop") == 1, (
        "#4625 F3: `get_onboarding_state` must read the projection through "
        "`_get_onboarding_projection_off_loop`"
    )
    assert "_get_onboarding_projection" not in callees, (
        "#4625 F3 regressed: `get_onboarding_state` reads the projection "
        "inline — it must ride the off-loop wrapper"
    )
    assert "_org_email" not in callees, (
        "#4625 F3 regressed: `get_onboarding_state` reads the org email "
        "inline — it must ride `asyncio.to_thread`"
    )


def test_onboarding_offload_wrappers_are_used():
    """A wrapper nothing calls is not a fix — and a rename would silently
    vacate the leg it was added for (#4625).

    Both files are scanned: ``_get_onboarding_projection_off_loop`` is defined
    in ``hosted_api.py`` but its caller is the MCP gate in ``mcp_server.py``.
    """
    called = {
        _callee_name(call.func)
        for path in (HOSTED_API, MCP_SERVER)
        for call in ast.walk(ast.parse(path.read_text()))
        if isinstance(call, ast.Call)
    }
    missing = sorted(_ONBOARDING_OFFLOAD_WRAPPERS - called)
    assert not missing, (
        f"the #4625 offload wrapper(s) {missing} are never called — a leg they "
        "were added for has silently regressed or been renamed"
    )


def test_sync_mcp_tools_stay_off_loop():
    """The dispatch assumption behind scanning only ASYNC ``mcp_server`` bodies.

    fastmcp's ``FunctionTool.from_function`` defaults ``run_in_thread=True`` and
    ``FunctionTool._execute`` sends a sync tool body through
    ``anyio.to_thread.run_sync``, so the sync onboarding tools are already off
    the loop. If that default flips, they become on-loop work and this scan's
    scope is wrong — fail HERE rather than silently.
    """
    from fastmcp.tools import FunctionTool
    assert FunctionTool.model_fields["run_in_thread"].default is True, (
        "fastmcp's sync-tool dispatch default changed — the sync MCP tools may "
        "now run on the event loop; re-scope the #4625 mcp_server scan"
    )


def test_both_probes_are_dispatched_through_their_coordinators():
    """#2850 x #2988 — ``health_ready`` must not run either plane probe inline.

    The #2988 guard pinned ``asyncio.to_thread(_probe_db)``. #2850 replaced that
    with dedicated single-flight coordinators on a private daemon worker, which
    is strictly stronger: ``to_thread`` rides the SHARED default executor, so a
    timed-out probe leaks a worker out of the pool every other request depends
    on, and the submission queue is unbounded. The INVARIANT this pins is
    unchanged — the handler must not perform the synchronous network I/O itself
    — so the mechanism pin moves with the mechanism instead of being dropped.
    """
    node = _handler("health_ready")
    dispatched = {
        call.func.value.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "run"
        and isinstance(call.func.value, ast.Name)
    }
    assert {"_READY_PROBE", "_CONTROL_PLANE_PROBE"} <= dispatched, (
        f"probes not dispatched through their coordinators (found {sorted(dispatched)})"
    )
    # No to_thread fallback for the plane probes may creep back in.
    inline = [
        arg.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "to_thread"
        for arg in call.args
        if isinstance(arg, ast.Name)
    ]
    assert "_probe_db" not in inline and "_probe_control_plane" not in inline, (
        f"a plane probe is dispatched via the SHARED default executor ({sorted(inline)}) — "
        "use the dedicated HealthProbe coordinators instead"
    )


# Repo-owned POLICY ceiling for /health/ready's SEQUENTIAL worst case
# (``DB_PROBE_HARD_TIMEOUT + CONTROL_PLANE_HARD_TIMEOUT``).
#
# This is deliberately NOT derived from fly.toml. The historical proxy was that
# file's 15s ``[[services.http_checks]] timeout`` — removed by #2850 (2026-09-10)
# because the /health HTTP check flapped and de-registered the sole machine. Its
# successor is a TCP check whose 5s timeout times a KERNEL accept and is
# documented as "generous headroom, not a latency budget". The gate DOES now
# bound that request — ``deploy-health-gate.sh`` curls ``/health/ready`` with
# ``--max-time "$CURL_MAX_TIME_READY"`` (13 s by default) — but that bound is
# DERIVED from the very constants guarded here (~1.12x their 11.6 s sum), so it
# sits downstream of them and cannot act as an independent external deadline.
#
# Deleting the assertion instead would have silently unbounded the sum: the
# per-plane asserts below compare each bound to its own inner total, so doubling
# CONTROL_PLANE_HARD_TIMEOUT would pass every remaining assertion. Keeping an
# explicit policy constant preserves that tripwire without pretending the number
# is deploy-derived. 15.0s is the budget the old routing check implied; whether
# it should now be re-derived from the client bound is a SEPARATE decision
# (#2850 follow-up) — do not take it silently here.
READY_WORST_CASE_BUDGET_S = 15.0


def _boot_prewarm_default_bound_s() -> float:
    """The boot pre-warm's own default bound, read from the shipped script.

    #13674 added `_prewarm_embedder` to `entrypoint.sh`: it pays the embedder's
    cold import BEFORE `exec`, bounded by
    ``TORTOISE_BOOT_EMBEDDER_WARMUP_TIMEOUT_S`` (default 300 s). That bound is
    the quantity a fly health check's ``grace_period`` has to clear — a check
    whose grace expires while the boot is still legitimately working reports a
    healthy boot as failing, and a boot that fails its checks is a restart
    loop.

    Read from the script rather than restated here so the fly.toml assertion
    below cannot drift from the bound it derives from.
    """
    src = (REPO / "entrypoint.sh").read_text()
    match = re.search(
        r'TORTOISE_BOOT_EMBEDDER_WARMUP_TIMEOUT_S:-([0-9]+)', src)
    assert match, (
        "entrypoint.sh no longer declares a default "
        "TORTOISE_BOOT_EMBEDDER_WARMUP_TIMEOUT_S — the fly.toml grace "
        "derivation has nothing to compare against (#13674)"
    )
    return float(match.group(1))


def _grace_period_s(block: dict, label: str) -> float:
    """A check block's ``grace_period`` as seconds, failing loudly on a typo."""
    raw = block.get("grace_period")
    assert isinstance(raw, str) and re.fullmatch(r"[0-9]+s", raw), (
        f"{label} has no usable `grace_period` ({raw!r}) — its boot-window "
        "coverage cannot be evaluated"
    )
    return float(raw[:-1])


def _fly_check_budget_proxy_s() -> float | None:
    """fly.toml's configured ``[[services.http_checks]] timeout``, in seconds.

    NOTE this check targeted ``/health`` — pure in-memory — NOT ``/health/ready``.
    It was borrowed only as a coarse, repo-owned BUDGET PROXY for the readiness
    surface. That surface is now curled WITH a client bound
    (``deploy-health-gate.sh``: ``--max-time "$CURL_MAX_TIME_READY"``, 13 s), but
    the bound is itself derived from these constants, so it is not an
    independent deadline for them — there is still no external quantity.

    Returns ``None`` ONLY when fly.toml genuinely configures no ``http_checks``
    at all (the deliberate #2850 migration). EVERY other state that leaves the
    budget configured-but-unusable RAISES.

    Collapsing those into ``None`` would silently disarm the ceiling: the
    caller's ``else`` branch passes whenever ``tcp_checks`` is present, so
    "budget absent" and "budget unreadable" must never share a return value.
    A typo like ``timeout = "15x"`` — or a non-finite ``inf``, which would make
    ``ready_worst_case < ceiling`` trivially true — has to FAIL LOUDLY rather
    than quietly skip the assertion this test exists to make.
    """
    path = REPO / "fly.toml"
    assert path.exists(), (
        f"fly.toml is missing at {path} — cannot read the health budget proxy"
    )
    try:
        services = tomllib.loads(path.read_text())["services"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AssertionError(
            f"fly.toml has no readable services block ({exc!r}) — the "
            "cross-endpoint ceiling cannot be evaluated"
        ) from exc
    # This proxy reads ``services[0]``. If fly.toml ever grows a second
    # [[services]] block carrying the http_checks budget, services[0] would
    # have none, the guard below would return None, and the caller's else
    # branch (which only asks services[0] for tcp_checks) would pass — the
    # same silent disarm, reached a different way. Pin the single-service
    # assumption so an unexpected shape fails loudly instead.
    assert isinstance(services, list) and len(services) == 1, (
        "fly.toml must define exactly ONE [[services]] block for the "
        f"cross-endpoint budget proxy to be meaningful; found {services!r}"
    )
    svc = services[0]
    assert isinstance(svc, dict), (
        f"fly.toml services[0] is not a table ({svc!r}) — the cross-endpoint "
        "ceiling cannot be evaluated"
    )
    # #2850 (2026-09-10) removed [[services.http_checks]] deliberately: the
    # /health HTTP check flapped and de-registered the sole machine, costing
    # ~35 min of unreachability while the process was alive on loopback. It
    # was replaced by [[services.tcp_checks]], whose ``timeout`` (5s) is
    # documented in fly.toml as "generous headroom, not a latency budget" —
    # it times a KERNEL accept, not an application response, so borrowing it
    # as a /health/ready budget proxy would be a different quantity entirely
    # (and smaller than the ready worst case, so it cannot serve as a ceiling).
    # There is consequently NO HTTP-check budget left to compare against here.
    # The top-level ``[checks.loop_liveness]`` (shipped #3447) does NOT restore
    # one: it is a loop-liveness check (fly.toml documents its timeout as 5s,
    # below the ~11.6s sum), it is a TOP-LEVEL ``[checks]`` entry rather than a
    # ``services[0].http_checks`` one, and this reader does not consume it. The
    # cross-endpoint bound now lives in ``READY_WORST_CASE_BUDGET_S``, and the
    # caller's else branch MODELS that one entry explicitly (identity, bounds,
    # and that it does not feed the ceiling) while still failing closed on any
    # OTHER top-level ``[checks]`` entry.
    if "http_checks" not in svc:
        return None
    try:
        raw = svc["http_checks"][0]["timeout"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AssertionError(
            "fly.toml configures http_checks but its [0].timeout is unreadable "
            f"({svc['http_checks']!r}) — the cross-endpoint ceiling is "
            "being silently disarmed; fix the reader or the config"
        ) from exc
    try:
        raw_text = str(raw).strip()
        # Strip a SINGLE trailing unit; only an exact one is a Fly duration.
        if raw_text.endswith("s"):
            raw_text = raw_text[:-1]
        # Reject anything that is not a plain decimal. The old
        # ``float(str(raw).rstrip("s"))`` was far too lenient: ``rstrip`` strips
        # a CHARACTER SET, so "15ss" -> "15", and ``float`` also accepts
        # "1_000" and "1e3". Leading/trailing whitespace IS still trimmed
        # before this check (deliberate normalization of a TOML string); the
        # point of the regex is the numeric shape, not the padding.
        assert re.fullmatch(r"\d+(?:\.\d+)?", raw_text), (
            f"fly.toml http_check timeout {raw!r} is not a plain duration — the "
            "cross-endpoint ceiling is being silently disarmed"
        )
        value = float(raw_text)
    except AssertionError:
        raise
    except ValueError as exc:
        raise AssertionError(
            f"fly.toml http_check timeout {raw!r} is not a duration ({exc!r}) — "
            "the cross-endpoint ceiling is being silently disarmed"
        ) from exc
    # A non-finite budget is WORSE than a malformed one: ``ready_worst_case <
    # inf`` is trivially true, so the ceiling would pass while bounding nothing.
    # ``nan`` happens to fail loudly on the comparison, but reject both rather
    # than depend on which side of the operator it lands.
    assert math.isfinite(value), (
        f"fly.toml http_check timeout {raw!r} parses to a non-finite value "
        f"({value!r}) — the cross-endpoint ceiling would be silently disarmed"
    )
    return value


def test_every_plane_probe_is_hard_bounded_and_fail_closed():
    """The bound is what makes the endpoint ANSWER when a plane black-holes.

    The bound now lives on each ``HealthProbe`` rather than in a per-handler
    ``wait_for``, so pin BOTH the single-source-of-truth equality (the signature
    default IS the shared module constant) AND the ordering property (it clears
    the DB probes' loose outer-alignment bound — ``PROBE_DB_TOTAL_TIMEOUT`` is
    deliberately an OVER-ESTIMATE of the probes' real total, NOT that total —
    plus the ENFORCED SDK-acquisition phase), plus each plane's fail-closed flag
    and the liveness refresher's alignment. ``_READY_PROBE_TIMEOUT_S`` is gone
    with the mechanism it bounded; a reintroduced per-handler literal would be
    an unreasoned second source of truth.
    """
    import inspect

    import tortoise.hosted_api as mod
    from tortoise.monitoring import (
        PROBE_DB_TOTAL_TIMEOUT,
        PROBE_HARD_TIMEOUT,
        PROBE_SDK_ACQUISITION_BUDGET,
    )

    default = inspect.signature(mod.HealthProbe.__init__).parameters["timeout"].default
    # (1) SINGLE-SOURCE-OF-TRUTH PIN. The signature default must BE the shared
    # module constant, not a hand-typed literal: a safe-LOOKING literal (a
    # reviewer proved ``6.0``) satisfies the ordering property below while
    # silently diverging from the constant the module derives and documents.
    assert default == PROBE_HARD_TIMEOUT, (
        "HealthProbe's default wall bound must be the shared module constant "
        f"PROBE_HARD_TIMEOUT ({PROBE_HARD_TIMEOUT}s), not a hand-typed literal "
        f"(got {default}s)"
    )
    # (2) ORDERING PROPERTY. The default must clear the DB probes' loose
    # outer-alignment bound (``PROBE_DB_TOTAL_TIMEOUT`` — deliberately an
    # OVER-ESTIMATE of probe_db's real total, NOT the exact inner total — plus
    # the ENFORCED SDK-acquisition phase). Since #3446 no term of this sum is an
    # unbounded phase: one is a deadline ``probe_db`` ENFORCES and the other is
    # a deliberate over-estimate of a term that is itself enforced. The residual
    # is still STRANDING (a phase that overruns its deadline is abandoned, not
    # cancelled), not an unenforced phase — see
    # monitoring.PROBE_MAX_SUPERSEDES.
    inner_total = PROBE_DB_TOTAL_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET
    assert default > inner_total, (
        f"HealthProbe's default wall bound ({default}s) does not clear the DB "
        f"probes' loose outer-alignment bound ({inner_total}s — an OVER-ESTIMATE, "
        "not the exact total) — an omitted timeout "
        "strands a worker thread on every timeout (#2988)"
    )
    assert "_READY_PROBE_TIMEOUT_S" not in HOSTED_API.read_text(), (
        "the superseded per-handler readiness bound is back — the bound belongs "
        "to HealthProbe (one reasoned place)"
    )
    for name in ("_READY_PROBE", "_CONTROL_PLANE_PROBE"):
        probe = getattr(mod, name)
        assert probe._timeout > 0, f"{name} has no usable bound"
        assert probe._fresh_only is True, (
            f"{name} must be fresh_only=True — readiness is a FAIL-CLOSED gate and "
            "must never answer 200 from a verdict older than its read budget (#1384/#2850)"
        )
    # ``_HEALTH_PROBE`` is the NON-fresh refresher that feeds /health
    # (``fresh_only`` is False BY DESIGN), so it cannot join the loop above —
    # assert its ordering SEPARATELY, and pin the identity too. The ordering
    # check alone is satisfied by the class DEFAULT, so it cannot catch an
    # accidental drop of ``timeout=DB_PROBE_HARD_TIMEOUT`` from the
    # construction. Only _READY_PROBE used to be pinned at all.
    assert mod._HEALTH_PROBE._timeout == mod.DB_PROBE_HARD_TIMEOUT, (
        "the /health refresher must pass the explicit DB_PROBE_HARD_TIMEOUT — "
        "the ordering assertion below is satisfied by the class default too, "
        "so it cannot catch a dropped timeout= on its own"
    )
    assert mod._HEALTH_PROBE._timeout > inner_total, (
        f"/health's refresher bound ({mod._HEALTH_PROBE._timeout}s) must clear "
        f"_probe_db's loose outer-alignment bound ({inner_total}s = the "
        f"over-estimate PROBE_DB_TOTAL_TIMEOUT {PROBE_DB_TOTAL_TIMEOUT}s + the "
        f"{PROBE_SDK_ACQUISITION_BUDGET}s ENFORCED SDK-acquisition phase), or it "
        "abandons a live worker on every timeout (#2988). The phase is bounded "
        "(#3446); what remains is stranding — a phase that overruns is "
        "abandoned, not cancelled."
    )


def test_each_plane_bound_sits_above_its_own_client_timeout(monkeypatch):
    """The #2988 layered-timeout ordering, expressed PER PLANE.

    Abandoning a probe does not stop its thread — ``wait_for`` cancels the
    awaitable, not the worker (CPython #87185), so the worker stays parked in
    its socket read. The defence is ordering: keep the outer bound ABOVE the
    probe's loose inner figure (``PROBE_DB_TOTAL_TIMEOUT`` — deliberately an
    OVER-ESTIMATE, not the exact inner total), so the inner bound normally fires
    first and the thread returns by itself. For the DB plane the acquisition
    phase is now ENFORCED (#3446 — a bounded phase of ``probe_db``) and the
    remaining inner figure is a deliberate over-estimate of an enforced term,
    so nothing in the sum is an unbounded phase; the residual is still
    stranding: a phase that overruns its own deadline is abandoned, not
    cancelled. For the CONTROL plane it remains a best-effort ALIGNMENT:
    httpx's ``read`` is per-read, so that inner request has no enforceable
    total.

    #2850 initially INVERTED this (2s outer vs a 5s inner on the control plane)
    and leaned on ``PROBE_MAX_SUPERSEDES`` instead. That rationale was
    overstated: the supersede counter RESETS on any live completion, so it caps
    a single wedge episode rather than the process lifetime. Both properties
    are now asserted at once — each bound is above its own loose inner figure
    (an OVER-ESTIMATE of the inner total, not the exact one) — AND the probe
    still runs on a dedicated coordinator rather than the shared default pool.

    This test is THE canonical per-plane tripwire (the structural test above
    deliberately does not duplicate these predicates): raise a PHASE in
    ``CONTROL_PLANE_PROBE_PHASES`` above its plane's bound and it fails. (It
    does NOT cover the client-level ``SupabaseControlPlane(timeout=...)``
    default — that is per-phase too, which is why the probe overrides it
    per-request rather than relying on it.)

    2026-09-13 (#3458): the cross-endpoint ceiling is asserted in TWO parts.
    (1) UNCONDITIONALLY, ``ready_worst_case < READY_WORST_CASE_BUDGET_S`` — a
    repo-owned POLICY constant (15.0s, the budget fly.toml's old routing check
    implied). This is the part that keeps the SUM bounded: the per-plane
    asserts above each compare a bound to its own inner total, so without it a
    change doubling ``CONTROL_PLANE_HARD_TIMEOUT`` would pass everything.
    (2) Additionally, ``ready_worst_case < fly.toml's http_check timeout`` WHEN
    fly.toml exposes one. #2850 removed ``[[services.http_checks]]`` (the
    /health HTTP check flapped and de-registered the sole machine), so today
    the only external bound is the TCP replacement — whose 5s timeout is
    documented as headroom, not a latency budget, and cannot serve as a
    ceiling. When no http_check budget exists the test asserts instead that the
    documented replacement (``[[services.tcp_checks]]``) IS present, that the
    top-level ``[checks.loop_liveness]`` entry this repo now ships IS present
    and carries its own documented bounds (and is NOT the readiness ceiling),
    and that no OTHER top-level ``[checks]`` entry has appeared — so removing,
    altering or shadowing the checks block reds here rather than silently
    passing.
    """
    import httpx

    import tortoise.hosted_api as mod
    import tortoise.supabase_control as sc
    from tortoise.monitoring import PROBE_DB_TOTAL_TIMEOUT, PROBE_TIMEOUT

    # Data plane: since #3143 probe_db's PLATFORM shape (no explicit
    # allowance) has ONE caller deadline of PROBE_TIMEOUT — the #1565 retry
    # rides the REMAINDER instead of taking a second bound — so its real total
    # is ~PROBE_TIMEOUT. PROBE_DB_TOTAL_TIMEOUT (2 x PROBE_TIMEOUT + the retry
    # delay) is now deliberately a LOOSE OVER-ESTIMATE kept as the
    # outer-alignment figure a coordinator is sized ABOVE, NOT the exact inner
    # total. The assertion still targets that loose figure on purpose: it is
    # the STRICTER check (the readiness bound must clear the over-estimate
    # too), so it cannot pass while the real ~1.5s total is unguarded. Bounding
    # against the bare per-attempt figure instead is what produced the
    # historical inversion (2.0 > 1.5 while the then-real total was ~3.1s,
    # before #3143 made the retry ride the remainder).
    assert mod._READY_PROBE._timeout > PROBE_DB_TOTAL_TIMEOUT, (
        f"the FalkorDB readiness bound ({mod._READY_PROBE._timeout}s) must exceed "
        f"probe_db's loose outer-alignment bound ({PROBE_DB_TOTAL_TIMEOUT}s = 2 x "
        f"{PROBE_TIMEOUT}s + the retry delay) or the outer bound wins the race and "
        "strands a worker thread per timeout (#2988)"
    )

    # Control plane: the probe request carries its OWN composed per-request
    # timeout whose phases SUM to CONTROL_PLANE_PROBE_TOTAL_S. Assert against
    # that composed TOTAL — NOT SupabaseControlPlane's 5.0s constructor default,
    # which httpx applies PER PHASE (connect/read/write/pool) and is therefore
    # not a deadline at all: a multi-phase stall could run ~15-20s and outrun
    # the outer bound.
    assert mod.CONTROL_PLANE_HARD_TIMEOUT > mod.CONTROL_PLANE_PROBE_TOTAL_S, (
        f"the control-plane bound ({mod.CONTROL_PLANE_HARD_TIMEOUT}s) must exceed the "
        f"probe request's composed total ({mod.CONTROL_PLANE_PROBE_TOTAL_S}s) or the "
        "outer bound wins the race and strands a worker thread (#2988)"
    )
    assert sum(mod.CONTROL_PLANE_PROBE_PHASES.values()) == mod.CONTROL_PLANE_PROBE_TOTAL_S, (
        "DRIFT GUARD (NOT a bound): CONTROL_PLANE_PROBE_TOTAL_S must remain the "
        "sum of the request's per-phase timeouts"
    )
    assert mod._CONTROL_PLANE_PROBE._timeout == mod.CONTROL_PLANE_HARD_TIMEOUT, (
        "the control-plane coordinator must use the derived bound"
    )

    # Behavioural half: the composed timeout must actually reach the request.
    # A constant nothing passes is dead code, and the client would silently keep
    # its per-phase default.
    seen: dict = {}

    class _CapturingControlPlane:
        def query(self, table, *, select=None, filters=None, method="GET",
                  json_body=None, order=None, limit=None, timeout=None):
            seen["timeout"] = timeout
            seen["table"] = table
            return []

    monkeypatch.setattr(sc, "get_control_plane", lambda: _CapturingControlPlane())
    assert mod._probe_control_plane()["ok"] is True
    passed = seen["timeout"]
    assert isinstance(passed, httpx.Timeout), (
        f"the control-plane probe passed {passed!r} — it must pass a composed "
        "httpx.Timeout, or the per-phase default stays in force"
    )
    assert (passed.connect + passed.read + passed.write + passed.pool) \
        == mod.CONTROL_PLANE_PROBE_TOTAL_S, (
        "the probe request's phases must sum to CONTROL_PLANE_PROBE_TOTAL_S"
    )

    # /health/ready runs the two planes SEQUENTIALLY, so its worst case is the
    # sum of the two bounds. That sum is bounded UNCONDITIONALLY against the
    # repo-owned policy ceiling below — the per-plane asserts above bound each
    # phase against its own inner total, which does NOT bound the sum (doubling
    # CONTROL_PLANE_HARD_TIMEOUT would pass all of them).
    #
    # Historically the sum was compared to fly.toml's 15s http_check timeout.
    # #2850 (2026-09-10) removed that check, so the external proxy is gone and
    # READY_WORST_CASE_BUDGET_S re-homes the same bound as an explicit policy
    # constant rather than deleting the assertion. When fly.toml DOES expose an
    # http_check budget it is checked too, as a stricter additional bound.
    ready_worst_case = mod.DB_PROBE_HARD_TIMEOUT + mod.CONTROL_PLANE_HARD_TIMEOUT
    assert ready_worst_case < READY_WORST_CASE_BUDGET_S, (
        f"/health/ready's sequential worst case ({ready_worst_case}s) must stay "
        f"under the repo-owned policy ceiling ({READY_WORST_CASE_BUDGET_S}s). "
        "This is a POLICY constant, not deploy-derived: the gate's client "
        "bound on /health/ready (--max-time 13 s) is itself derived from these "
        "constants, and fly.toml's 15s http_check was removed by #2850. Raise "
        "the constant deliberately if the bound "
        "genuinely needs to grow; do not delete the assertion."
    )
    ceiling = _fly_check_budget_proxy_s()
    if ceiling is not None:
        # Stricter, when fly.toml happens to configure an HTTP check budget.
        assert ready_worst_case < ceiling, (
            f"/health/ready's sequential worst case ({ready_worst_case}s) must stay "
            f"under fly.toml's http_check timeout ({ceiling}s), borrowed ONLY as a "
            "coarse budget proxy for /health/ready (that check actually targets "
            "/health, and the gate's own --max-time on /health/ready is derived "
            "from these constants, so it is not an independent deadline)"
        )
    else:
        # No HTTP-check budget in fly.toml (the #2850 state). Make that ABSENCE a
        # positive assertion rather than a silent skip: it may only mean the
        # documented HTTP->TCP migration, so the SERVICES replacement
        # ([[services.tcp_checks]]) must be present — deleting THAT block reds
        # immediately below. (The separate top-level [checks] block has its own
        # fail-closed absence assertion at the end of this branch; this paragraph
        # covers the services check only, not `[checks]`.)
        #
        # 2026-09-17 (#3447): the top-level `[checks.loop_liveness]` entry the
        # old guard failed closed on has LANDED. A flat `"checks" not in _cfg`
        # would now forbid the shipped config outright; widening it to "any
        # top-level table is fine" would delete the guard. Instead MODEL the
        # known entry explicitly: assert its identity and its bounds, and assert
        # it cannot feed the readiness ceiling — any OTHER top-level check still
        # reds, so a future unmodelled `[checks]` entry cannot escape this
        # analysis.
        #
        # It is NOT wired into READY_WORST_CASE_BUDGET_S (the message's other
        # offered resolution) because it is a DIFFERENT quantity: 9090/healthz
        # is a dedicated listener off the client's request path, and the check's
        # 5s timeout times loop liveness, not a request — it would TIGHTEN the
        # 11.6s readiness worst case to a value about a different surface, i.e.
        # silently disarm the ceiling it is supposed to guard.
        _cfg = tomllib.loads((REPO / "fly.toml").read_text())
        assert _cfg["services"][0].get("tcp_checks"), (
            "fly.toml exposes NEITHER an http_check budget proxy NOR the "
            "tcp_checks that replaced it (#2850) — the services checks block "
            "was removed or altered without the documented migration"
        )
        # ── #13674: this block's grace must ALSO clear the boot pre-warm ────
        # `[[services.tcp_checks]]` and `[checks.loop_liveness]` carry SEPARATE
        # `grace_period` keys. The PR under review raised the top-level one and
        # left this one behind, which is the drift this half exists to catch:
        # whichever check fires first inside the boot window still restarts the
        # machine. Both are graded against the SAME derived quantity — the
        # pre-warm's own bound — not against a literal, so a future retune of
        # the pre-warm moves this assertion with it.
        tcp_checks = _cfg["services"][0]["tcp_checks"]
        assert isinstance(tcp_checks, list) and len(tcp_checks) == 1, (
            "fly.toml must define exactly ONE [[services.tcp_checks]] entry "
            f"for its boot-window coverage to be evaluable; found {tcp_checks!r}"
        )
        boot_bound_s = _boot_prewarm_default_bound_s()
        tcp_grace_s = _grace_period_s(tcp_checks[0], "[[services.tcp_checks]]")
        assert tcp_grace_s > boot_bound_s, (
            "[[services.tcp_checks]].grace_period "
            f"({tcp_grace_s:.0f}s) does not clear the boot pre-warm's own bound "
            f"({boot_bound_s:.0f}s, entrypoint.sh `_prewarm_embedder`) — the "
            "TCP check would start failing while the boot was still legitimately "
            "paying the cold import, and a boot that fails its checks is a "
            "restart loop (#13674). `[checks.loop_liveness]` is a SEPARATE "
            "key; fixing one does not cover the other."
        )
        checks = _cfg.get("checks")
        if checks is not None:
            assert isinstance(checks, dict) and set(checks) == {"loop_liveness"}, (
                "fly.toml carries an unmodelled top-level [checks] entry: "
                f"{sorted(checks) if isinstance(checks, dict) else checks!r}. Only "
                "the loop-liveness check (#3447) is modelled here. A new top-level "
                "check also gates flyctl's deploy wait and may bound the readiness "
                "surface — add it to this model (identity + bounds + whether it "
                "feeds READY_WORST_CASE_BUDGET_S) rather than letting it escape "
                "the cross-endpoint analysis."
            )
            ll = checks["loop_liveness"]
            assert isinstance(ll, dict), (
                f"[checks.loop_liveness] is not a table ({ll!r}) — its bounds "
                "cannot be evaluated"
            )
            assert ll.get("type") == "http" and ll.get("path") == "/healthz", (
                "[checks.loop_liveness] must probe the app's dedicated HTTP "
                f"/healthz listener; got type={ll.get('type')!r} "
                f"path={ll.get('path')!r}"
            )
            assert ll.get("port") == 9090, (
                "[checks.loop_liveness] must target the dedicated 9090 listener, "
                "NOT the client-facing 8000 plane — its whole point is to be off "
                f"the request path; got port={ll.get('port')!r}"
            )
            assert ll.get("method", "get") == "get", (
                "[checks.loop_liveness] must be a GET — the handler 405s anything "
                "else (monitoring.py _method_not_allowed), and flyctl's deploy "
                "wait requires every reported check to pass, so a non-GET fails "
                f"every deploy; got {ll.get('method')!r}"
            )
            # Its OWN documented bounds (fly.toml §6.4): pin them so a silent
            # edit to the interval/timeout/grace cannot pass through the model.
            #
            # ⛔ #13674 raised the GRACE from 180s to 420s, and this pin is the
            # thing that made the unpropagated half of that change visible: the
            # boot pre-warm pays a measured 195.8 s cold import BEFORE uvicorn
            # binds (entrypoint.sh `_prewarm_embedder`), so a 180 s grace started
            # failing checks while the boot was still legitimately working — a
            # restart loop, the same outage wearing a different hat. 420 s leaves
            # ~220 s of headroom over the measurement.
            #
            # ⛔ BOTH VALUES ARE SEPARATE CONFIG KEYS. `[[services.tcp_checks]]`
            # and `[checks.loop_liveness]` each carry their own `grace_period`;
            # raising one and not the other leaves a check that still fires
            # inside the boot window. This assertion grades the top-level
            # `[checks]` block (the branch reached when
            # `_fly_check_budget_proxy_s()` returns None — there is no
            # `[[services.http_checks]]` on this head); the
            # `[[services.tcp_checks]]` half is graded a few lines above, in
            # this same branch, because a model that only pinned one of the two
            # is exactly how the pair drifts apart.
            interval, timeout, grace = "15s", "5s", "420s"
            assert (ll.get("interval"), ll.get("timeout"), ll.get("grace_period")) \
                == (interval, timeout, grace), (
                    "[checks.loop_liveness] bounds drifted from the documented "
                    f"{interval}/{timeout}/{grace}: got interval={ll.get('interval')!r} "
                    f"timeout={ll.get('timeout')!r} grace_period={ll.get('grace_period')!r}"
                )
            assert _grace_period_s(ll, "[checks.loop_liveness]") > boot_bound_s, (
                "[checks.loop_liveness].grace_period does not clear the boot "
                f"pre-warm's own bound ({boot_bound_s:.0f}s) — see the "
                "[[services.tcp_checks]] assertion above (#13674)"
            )
            # NOT a readiness budget. Its 5s timeout sits BELOW /health/ready's
            # sequential worst case, so borrowing it as a ceiling would be a
            # silent DISARM; and _fly_check_budget_proxy_s — the only reader —
            # consumes services[0].http_checks, never a top-level check (which is
            # exactly why it returned None and put this branch in force).
            loop_timeout_s = float(timeout[:-1])
            assert loop_timeout_s < ready_worst_case, (
                "[checks.loop_liveness] timeout must stay BELOW /health/ready's "
                f"sequential worst case ({ready_worst_case}s) — it bounds loop "
                "liveness, not a readiness request, so it cannot serve as the "
                "cross-endpoint ceiling"
            )
            assert loop_timeout_s != READY_WORST_CASE_BUDGET_S, (
                "[checks.loop_liveness] timeout must not BE the readiness policy "
                "ceiling (READY_WORST_CASE_BUDGET_S) — the policy constant is "
                "independent of this check, not borrowed from it"
            )
        else:
            # Failure #3447 exists to catch, stated as the branch's own contract:
            # an ABSENT top-level [checks] block is not the unmodelled case above
            # and must not skip the model. In the #2850 state this block is the
            # only application-level probe in the file — every remaining check is
            # kernel-served (services.tcp_checks) and therefore blind to a
            # stalled-but-running event loop. Deleting it is exactly the mistake
            # that needs a mandatory post-merge `flyctl checks list`, so the
            # tripwire has to red here rather than delegate that to the operator.
            raise AssertionError(
                "fly.toml has NO top-level [checks] block: got "
                f"{checks!r}. Absence is NOT modelled — in the #2850 state "
                "[checks.loop_liveness] is the only check that can see a STALLED "
                "event loop (services.tcp_checks is kernel-served and cannot). "
                "Restore [checks.loop_liveness] or record its removal AND its "
                "replacement here deliberately."
            )


def test_db_probe_bound_covers_the_sdk_acquisition_prefix():
    """The DB probes' bound clears the whole worker path ``probe_db`` runs.

    ``_probe_db`` is ``probe_db(acquire=_acquire_probe_sdk)``: since #3446 the
    SDK lookup runs INSIDE ``probe_db`` as a bounded phase under
    ``PROBE_SDK_ACQUISITION_BUDGET``, not as a prefix on the coordinator's
    thread before the call. In URI mode (the hosted steady state) that phase is
    ~free — the SDK's projection is LAZY and the connect happens inside
    ``probe_db``'s own per-attempt bound. On the EMBEDDED path (cold
    ``_probe_sdk`` cache / ``_probe_sdk_reset()``) the anchor path connects
    EAGERLY and runs real queries, so the phase is REPORTED as failed when it
    cannot finish inside its budget — the budget bounds the PHASE, not the
    interior. The bound is DERIVED as ``PROBE_DB_TOTAL_TIMEOUT`` +
    ``PROBE_SDK_ACQUISITION_BUDGET`` — pin both the budget's source (so it
    cannot drift from projection) and the derivation (so a ``PROBE_TIMEOUT``
    change propagates instead of leaving a stale hand-typed literal).
    """
    import tortoise.hosted_api as mod
    from tortoise.monitoring import (
        PROBE_DB_TOTAL_TIMEOUT,
        PROBE_HARD_TIMEOUT,
        PROBE_SDK_ACQUISITION_BUDGET,
    )
    from tortoise.projection import _DB_CONNECT_TIMEOUT_DEFAULT

    assert PROBE_SDK_ACQUISITION_BUDGET == _DB_CONNECT_TIMEOUT_DEFAULT, (
        "the SDK-acquisition budget must track the redis client's default "
        "socket_connect_timeout (projection._DB_CONNECT_TIMEOUT_DEFAULT) — a "
        "drift makes the DB probe's bound dishonest"
    )
    # The bound is the SINGLE shared derived constant (hosted_api aliases it),
    # so a PROBE_TIMEOUT change propagates instead of leaving a stale literal.
    assert mod.DB_PROBE_HARD_TIMEOUT == PROBE_HARD_TIMEOUT, (
        "DB_PROBE_HARD_TIMEOUT must be the shared derived bound, not a second "
        "hand-typed literal"
    )
    # STRICTLY above the LOOSE outer-alignment figure (``PROBE_DB_TOTAL_TIMEOUT``
    # — deliberately an OVER-ESTIMATE of probe_db's real total, NOT the exact
    # inner total — PLUS the acquisition budget). Since #3446 the acquisition is
    # an ENFORCED phase (``probe_db(acquire=…)``); ``PROBE_DB_TOTAL_TIMEOUT``
    # itself is still an over-estimate nothing enforces, which is precisely why
    # this margin sits above the LOOSE figure. Equality would still be a race.
    assert mod.DB_PROBE_HARD_TIMEOUT > \
        PROBE_DB_TOTAL_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET, (
        "DB_PROBE_HARD_TIMEOUT must sit strictly above PROBE_DB_TOTAL_TIMEOUT + "
        "the SDK-acquisition budget, or the outer bound can win the race"
    )


def test_db_probe_inner_path_is_a_sum_of_enforced_deadlines():
    """#3446: the outer DB bound is DERIVED above a sum the code ENFORCES.

    The pre-#3446 defect was never the arithmetic — ``PROBE_HARD_TIMEOUT`` has
    always been ``PROBE_DB_TOTAL_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET +
    PROBE_DB_BOUND_MARGIN_S``. It was that ONE of the summed terms named a
    phase NOTHING bounded: the SDK acquisition ran inline on the coordinator's
    own thread. An outer bound can only be PROVEN above a sum of deadlines the
    code actually imposes, so the derivation was unsound while the constant
    looked right — which is why the previous test's ordering assertion passed
    and proved nothing.

    ``probe_db(acquire=…)`` closes that by making the acquisition a bounded
    phase. This test pins the resulting arithmetic; the ENFORCEMENT is pinned
    behaviourally in
    ``tests/test_monitoring.py::TestProbeDbBoundedAcquisition`` (the phase is
    abandoned at its budget, on the shared worker, exactly once per call) and
    the WIRING in ``tests/test_hosted_api.py``'s ``probe_db`` spy plus
    ``test_selfhost_health_probe_executor``'s AST check — deliberately not
    duplicated here.

    LOAD-BEARING — this test reads CONSTANTS only, so it can pin the derivation
    but cannot observe the enforcement. Its red is a constant move: set
    ``PROBE_DB_BOUND_MARGIN_S = 0.0`` (verified) and the derivation lock and
    the positive-margin assertion both red, which is what forces a re-derivation
    rather than a silent drift. The ENFORCEMENT itself is reddened where it is
    observable —
    ``tests/test_monitoring.py::TestProbeDbBoundedAcquisition`` (mutation:
    ``future.result(timeout=budget)`` -> ``future.result()``) — and the WIRING
    in ``tests/test_hosted_api.py``'s ``probe_db`` spy (mutation: revert
    ``_probe_db`` to ``probe_db(_probe_sdk)``) plus
    ``test_selfhost_health_probe_executor``'s AST check, neither duplicated
    here. A new phase added inside ``probe_db`` is NOT caught by any of them —
    see the warning in ``probe_db``'s docstring.
    """
    import tortoise.hosted_api as mod
    from tortoise.monitoring import (
        PROBE_DB_BOUND_MARGIN_S,
        PROBE_DB_TOTAL_TIMEOUT,
        PROBE_HARD_TIMEOUT,
        PROBE_RETRY_DELAY,
        PROBE_SDK_ACQUISITION_BUDGET,
        PROBE_TIMEOUT,
    )

    # (1) DERIVATION LOCK — the outer bound IS this sum, not a literal that
    # happens to match it. Moving any contributor moves the bound with it.
    assert PROBE_HARD_TIMEOUT == (
        PROBE_DB_TOTAL_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET
        + PROBE_DB_BOUND_MARGIN_S), (
        "PROBE_HARD_TIMEOUT drifted from the sum it is defined as "
        "(PROBE_DB_TOTAL_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET + "
        "PROBE_DB_BOUND_MARGIN_S)"
    )
    assert PROBE_DB_TOTAL_TIMEOUT == 2 * PROBE_TIMEOUT + PROBE_RETRY_DELAY, (
        "PROBE_DB_TOTAL_TIMEOUT drifted from the alignment structure it "
        "describes (2 x PROBE_TIMEOUT + PROBE_RETRY_DELAY)"
    )
    # A zero/negative margin would let the outer bound equal the inner sum —
    # the worker's own timeout and the coordinator's deadline would fire in the
    # same instant and the worker still needs a moment to record its result.
    assert PROBE_DB_BOUND_MARGIN_S > 0, (
        "the strict-above margin must be positive, or '> inner' degenerates "
        "into '== inner' and the race returns"
    )

    # (2) THE ENFORCED INNER TOTAL — the PLATFORM shape's real inner path is
    # the acquisition phase plus probe_db's single combined deadline. Since
    # #3446 both are deadlines ``probe_db`` imposes, so this is the sum the
    # outer bound has to clear; the loose PROBE_DB_TOTAL_TIMEOUT figure above
    # is deliberately an OVER-estimate and is the STRICTER check.
    platform_inner = PROBE_TIMEOUT + PROBE_SDK_ACQUISITION_BUDGET
    assert platform_inner < mod.DB_PROBE_HARD_TIMEOUT, (
        f"DB_PROBE_HARD_TIMEOUT ({mod.DB_PROBE_HARD_TIMEOUT}s) must exceed the "
        f"platform shape's enforced inner total ({platform_inner}s = "
        f"PROBE_TIMEOUT {PROBE_TIMEOUT}s + the acquisition phase "
        f"{PROBE_SDK_ACQUISITION_BUDGET}s)"
    )
    assert mod.DB_PROBE_HARD_TIMEOUT > PROBE_DB_TOTAL_TIMEOUT, (
        "the outer bound must also clear probe_db's own single deadline"
    )


# ── the selfhost twin of the same defect ───────────────────────────────────


def test_selfhost_ready_does_not_probe_on_the_loop():
    """``tortoise/selfhost.py::health_ready`` had the identical bug: it built the
    SDK and touched the DB inline. ``publish-selfhost.yml`` curls this endpoint
    on every publish, so it is the same outage vector in the other image.

    #3287 — the pin FLIPPED. It used to require ``asyncio.to_thread`` here,
    because that was #2988's fix. ``to_thread`` is no longer acceptable on this
    endpoint: it always submits to the event loop's SHARED default executor,
    whose queue is unbounded, so unrelated work can queue the probe past
    ``_READY_PROBE_TIMEOUT_S`` and make a HEALTHY DB report a false 503 — which
    fails the publish. The endpoint must dispatch through the module's own
    pool (``_submit_probe``) instead. Guarding the new shape here is what stops
    a refactor quietly reintroducing the shared pool.
    """
    node = _handler("health_ready", SELFHOST)
    offenders = [
        n.lineno
        for n in _walk_own_body(node)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in {"_get_proj", "query"}
    ]
    assert not offenders, (
        f"selfhost health_ready calls DB-touching code directly at line(s) {offenders} — "
        "synchronous DB work on the event loop (#2988)"
    )
    shared_pool = [
        call.lineno
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "to_thread"
    ]
    assert not shared_pool, (
        f"selfhost health_ready uses asyncio.to_thread at line(s) {shared_pool} — "
        "to_thread submits to the loop's SHARED default executor, where unrelated "
        "work starves the probe and a healthy DB reports a false 503 (#3287)"
    )
    dedicated = [
        call
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "_submit_probe"
    ]
    assert dedicated, (
        "selfhost health_ready dispatches nothing through the module's dedicated "
        "probe pool (_submit_probe) — #3287"
    )
    # Presence alone is not enough: a call whose future is dropped satisfies the
    # check above while the endpoint answers nothing. The future must be AWAITED,
    # so the probe's result is what the handler responds with.
    parents = {
        id(child): parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)
    }
    not_awaited = [
        call.lineno
        for call in dedicated
        if not any(a is not None and isinstance(a, ast.Await) for a in _ancestors(call, parents))
    ]
    assert not not_awaited, (
        f"selfhost health_ready calls _submit_probe at line(s) {not_awaited} but never "
        "awaits its future — the probe's result is discarded, so the endpoint answers "
        "whatever the fall-through path produces (#3287)"
    )


def test_selfhost_probe_is_bounded():
    node = _handler("health_ready", SELFHOST)
    assert any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "wait_for"
        for n in ast.walk(node)
    ), "selfhost health_ready's probe is unbounded — a black-holed DB would hang it"
    assert re.search(r"_READY_PROBE_TIMEOUT_S = ([\d.]+)", SELFHOST.read_text()), (
        "selfhost.py must own its bound as a module constant"
    )


# ── behavioural proof ──────────────────────────────────────────────────────


def _run(coro):
    return asyncio.run(coro)


def _fresh_coordinators(monkeypatch, mod, *, ready_timeout=None, control_timeout=None):
    """Start a behavioural probe test from NO in-flight probe and NO verdict.

    ⛔ A readiness read JOINS an in-flight probe (#2850 single-flight), so a
    test that inherits one from the test above answers from THAT probe's
    verdict instead of from the ``_probe_db`` / ``_probe_control_plane`` it just
    installed. That is not hypothetical: ``test_hung_data_plane...`` abandons a
    WEDGED data-plane worker (it never returns; the test only stops waiting for
    it), so ``test_hung_control_plane...`` joined it, failed closed on the
    DATA plane and reported ``Database unreachable`` — red ``test (e)`` on PR
    #10021 (run 40861595063), where the assertion reads ``assert 'Control
    plane' in 'Database unreachable'``. ``reset()`` is the coordinator's own
    documented escape hatch for exactly this (``HealthProbe.reset``: "used by
    tests and by app startup so each process/app instance begins from a clean
    probe state").

    It also sheds the *cached* verdict: with ``fresh_only=True`` a completed
    result stays serviceable for the read budget, so a leftover ``{ok: False}``
    from the previous test would answer this one (again naming the wrong
    plane).

    ⛔ The read-budget overrides go through ``monkeypatch.setattr`` — pytest's
    documented undo ("All modifications will be undone after the requesting
    test function or fixture has finished") is the ONLY thing that puts
    ``_timeout`` back. ``HealthProbe.reset()`` does not touch the bound
    (``tortoise/monitoring.py::HealthProbe.reset`` resets ``_seq``, ``_running``,
    ``_worker``, ``_result``, ``_started_at``, ``_completed_at``,
    ``_supersedes``), so a plain ``probe._timeout = value`` here rewrites the two
    process-global read budgets for the REST of the pytest session: this file's
    own bound pins (``_READY_PROBE._timeout == DB_PROBE_HARD_TIMEOUT``,
    ``_READY_PROBE._timeout > PROBE_DB_TOTAL_TIMEOUT``,
    ``_CONTROL_PLANE_PROBE._timeout == CONTROL_PLANE_HARD_TIMEOUT``) only passed
    because they are defined ABOVE the first override, and
    ``test_probe_reset_inflight_4608.py`` sorts AFTER this file and would drive
    ``_READY_PROBE.wait()`` on a 2.0s budget instead of 5.6s (review P2 on
    #10021) — definition/collection order doing the work ``monkeypatch`` is
    supposed to do.
    """
    mod._READY_PROBE.reset()
    mod._CONTROL_PLANE_PROBE.reset()
    if ready_timeout is not None:
        monkeypatch.setattr(mod._READY_PROBE, "_timeout", ready_timeout)
    if control_timeout is not None:
        monkeypatch.setattr(mod._CONTROL_PLANE_PROBE, "_timeout", control_timeout)


def test_loop_stays_responsive_while_probes_are_slow(monkeypatch):
    """The decisive test: with a probe that BUSY-WAITS, a blocking
    implementation starves the ticker. Deterministic by construction — the
    probe signals when it is actually running and the assertion is about ticks
    that happened WHILE it was pending, so scheduler jitter cannot flip it.

    (The first version of this test asserted a fixed tick count against a
    sleeping probe and false-failed ~1 run in 5 under the docker lane: the loop
    was merely descheduled, not blocked. A flaky guard in a registered CI
    surface is worse than no guard.)
    """
    import threading

    import tortoise.hosted_api as mod
    import tortoise.supabase_control as sc

    entered = threading.Event()
    release = threading.Event()

    def slow_probe():
        entered.set()
        release.wait(30)
        return {"ok": True, "latency_ms": 1.0, "error": None}

    monkeypatch.setattr(mod, "_probe_db", slow_probe)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    _fresh_coordinators(monkeypatch, mod)

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticker_task = asyncio.create_task(ticker())
        try:
            ready_task = asyncio.create_task(mod.health_ready())
            # The probe is dispatched before the first await completes; wait for
            # it to be inside its thread, then count ticks while it is pending.
            while not entered.is_set():
                await asyncio.sleep(0.01)
            before = ticks
            deadline = time.time() + 5.0
            while ticks - before < 3 and time.time() < deadline:
                await asyncio.sleep(0.01)
            pending_ticks = ticks - before
            release.set()
            result = await ready_task
        finally:
            release.set()
            ticker_task.cancel()
        return result, pending_ticks

    result, pending_ticks = _run(scenario())
    assert result["status"] == "ok"
    assert pending_ticks >= 3, (
        f"the event loop ticked {pending_ticks} times while the probe was pending — "
        "a blocking implementation freezes it at 0 (#2988)"
    )


def test_hung_data_plane_returns_503_within_the_bound(monkeypatch):
    """A black-holed probe must be REPORTED, not waited out.

    The latency is measured INSIDE the coroutine: ``asyncio.run`` joins the
    default executor at shutdown (``loop.shutdown_default_executor``), so wall
    time around it includes the still-running probe thread — in production the
    loop is long-lived and there is no such join.
    """
    import threading

    import tortoise.hosted_api as mod

    release = threading.Event()
    _fresh_coordinators(monkeypatch, mod, ready_timeout=0.2)
    monkeypatch.setattr(mod, "_probe_db", lambda: release.wait(30))

    async def scenario():
        started = time.time()
        try:
            with pytest.raises(HTTPException) as excinfo:
                await mod.health_ready()
        finally:
            release.set()
        return time.time() - started, excinfo.value

    elapsed, exc = _run(scenario())
    assert exc.status_code == 503
    assert elapsed < 1.2, (
        f"the endpoint waited {elapsed:.2f}s for a hung probe — the bound is not applied"
    )


def test_hung_control_plane_returns_503_within_the_bound(monkeypatch):
    import threading

    import tortoise.hosted_api as mod
    import tortoise.supabase_control as sc

    release = threading.Event()
    # BOTH coordinators: the data plane is healthy here, so a leftover in-flight
    # probe from the test above would be JOINED and would decide this answer.
    _fresh_coordinators(monkeypatch, mod, control_timeout=0.2)
    monkeypatch.setattr(mod, "_probe_db", lambda: {"ok": True, "latency_ms": 1.0, "error": None})
    monkeypatch.setattr(mod, "_probe_control_plane", lambda: release.wait(30))
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    async def scenario():
        started = time.time()
        try:
            with pytest.raises(HTTPException) as excinfo:
                await mod.health_ready()
        finally:
            release.set()
        return time.time() - started, excinfo.value

    elapsed, exc = _run(scenario())
    assert exc.status_code == 503
    assert "Control plane" in str(exc.detail)
    assert elapsed < 1.2, f"waited {elapsed:.2f}s for a hung control plane"


def test_ready_when_both_planes_answer(monkeypatch):
    """The happy path keeps the exact response shape the deploy gates consume."""
    import tortoise.hosted_api as mod
    import tortoise.supabase_control as sc

    monkeypatch.setattr(mod, "_probe_db", lambda: {"ok": True, "latency_ms": 2.0, "error": None})
    called = []

    def _fake_control():
        # #2850: the control-plane probe now RETURNS its verdict (the
        # coordinator reads `{"ok": ...}`); under #2988 success was implied by
        # not raising, so this stub used to return None.
        called.append(1)
        return {"ok": True, "latency_ms": 1.0, "error": None}

    _fresh_coordinators(monkeypatch, mod)
    monkeypatch.setattr(mod, "_probe_control_plane", _fake_control)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    assert _run(mod.health_ready()) == {
        "status": "ok",
        "db": "connected",
        "control_plane": "connected",
    }
    assert called == [1], "the control-plane probe did not run"


def test_dead_db_is_503_and_never_probes_the_control_plane(monkeypatch):
    import tortoise.hosted_api as mod
    import tortoise.supabase_control as sc

    _fresh_coordinators(monkeypatch, mod)
    monkeypatch.setattr(mod, "_probe_db", lambda: {"ok": False, "latency_ms": 0.0, "error": "down"})
    probed = []
    monkeypatch.setattr(mod, "_probe_control_plane", lambda: probed.append(1))
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    with pytest.raises(HTTPException) as excinfo:
        _run(mod.health_ready())
    assert excinfo.value.status_code == 503
    assert probed == []


def test_a_leftover_wedged_data_plane_probe_cannot_decide_the_control_plane_answer(
    monkeypatch,
):
    """The exact red that #10021's ``test (e)`` hit, made deterministic.

    ``HealthProbe.begin()`` JOINS an in-flight probe rather than starting a new
    one (#2850 single-flight). ``test_hung_data_plane_returns_503_within_the_bound``
    ABANDONS a wedged worker — ``run()`` stops waiting for it, the thread stays
    parked in ``release.wait`` — so the next readiness read joined that worker's
    verdict and named the DATA plane while the data plane was healthy:

        E  AssertionError: assert 'Control plane' in 'Database unreachable'
        tests/test_health_ready_nonblocking.py:2145

    Non-vacuous: without ``_fresh_coordinators``' data-plane reset the joined
    probe fails closed after this test's own ``ready_timeout`` and the
    assertion above reproduces (measured: it fails in ~2s).
    """
    import threading

    import tortoise.hosted_api as mod
    import tortoise.supabase_control as sc

    release = threading.Event()
    try:
        # 1. A data-plane probe is started and WEDGED; nothing releases it.
        _fresh_coordinators(monkeypatch, mod, ready_timeout=0.2)
        monkeypatch.setattr(mod, "_probe_db", lambda: release.wait(30))
        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        with pytest.raises(HTTPException) as first:
            _run(mod.health_ready())
        assert first.value.status_code == 503
        assert "Database" in str(first.value.detail)
        assert mod._READY_PROBE.info()["in_flight"] is True, (
            "the wedged data-plane worker is not in flight — this pin assumes "
            "it outlives its test, which is what makes begin() join it"
        )

        # 2. A healthy data plane + a wedged CONTROL plane. The answer must name
        #    the control plane; the leaked worker from step 1 must not decide it.
        monkeypatch.setattr(
            mod, "_probe_db",
            lambda: {"ok": True, "latency_ms": 1.0, "error": None},
        )
        monkeypatch.setattr(mod, "_probe_control_plane", lambda: release.wait(30))
        _fresh_coordinators(monkeypatch, mod, ready_timeout=2.0, control_timeout=0.2)
        with pytest.raises(HTTPException) as second:
            _run(mod.health_ready())
        assert second.value.status_code == 503
        assert "Control plane" in str(second.value.detail), (
            "the 503 named the WRONG plane — this read inherited an in-flight "
            f"data-plane probe: {second.value.detail!r}"
        )
    finally:
        release.set()


def test_every_behavioural_probe_test_starts_from_a_clean_coordinator():
    """No behavioural test may inherit a coordinator's in-flight probe.

    The leak that reddened ``test (e)`` on #10021 is not specific to one test:
    ANY test that installs its own ``_probe_db`` / ``_probe_control_plane`` and
    does not reset the coordinator that dispatches it can be answered by the
    previous test's probe. Structural pin, so a new behavioural test cannot
    reintroduce it by copy-paste.
    """
    tree = ast.parse(Path(__file__).read_text())
    probe_owners = {"_probe_db": "_READY_PROBE",
                    "_probe_control_plane": "_CONTROL_PLANE_PROBE"}
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
            continue
        installed = set()
        resets = set()
        delegates = False
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            name = _callee_name(call.func)
            if name == "setattr" and len(call.args) >= 2:
                target = call.args[1]
                if isinstance(target, ast.Constant) and target.value in probe_owners:
                    installed.add(probe_owners[target.value])
            elif name == "reset" and isinstance(call.func, ast.Attribute):
                owner = call.func.value
                if isinstance(owner, ast.Attribute) and owner.attr.endswith("_PROBE"):
                    resets.add(owner.attr)
            elif name == "_fresh_coordinators":
                delegates = True
        if delegates:
            continue
        missing = sorted(installed - resets)
        if missing:
            offenders.append(f"{node.name} -> {', '.join(missing)}")
    assert not offenders, (
        "these tests monkeypatch a probe function without resetting the "
        "coordinator that dispatches it, so a probe leaked by the test above "
        "can answer them (PR #10021's red `test (e)`): " + "; ".join(offenders)
    )

    # The `delegates` exemption above is only sound if the ONE delegated path
    # restores everything it mutates. `_fresh_coordinators` is exempted BY NAME,
    # so it is the one path outside the loop — pin it: a plain
    # `probe._timeout = …` there rewrites a process-global read budget for every
    # later test in the session (review P2), which is the same leak one
    # attribute over. `HealthProbe.reset()` does not restore the bound, so only
    # `monkeypatch.setattr` gives teardown something to undo.
    helper = next(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.FunctionDef) and n.name == "_fresh_coordinators"),
        None,
    )
    assert helper is not None, (
        "the delegation exemption names `_fresh_coordinators`, but this file "
        "defines no such helper — the exemption then hides nothing and the pin "
        "states a fact that is not true"
    )
    bound_writes = sorted({
        ast.unparse(target)
        for node in ast.walk(helper)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute) and target.attr == "_timeout"
    })
    assert not bound_writes, (
        "`_fresh_coordinators` writes a probe read budget by plain assignment ("
        + ", ".join(bound_writes)
        + "); `HealthProbe.reset()` does not restore `_timeout`, so the bound "
        "stays rewritten for the rest of the pytest session and this file's own "
        "bound pins only pass because they run first — route it through "
        "`monkeypatch.setattr` so teardown restores it (review P2 on #10021)"
    )


def test_the_fresh_coordinators_helper_restores_every_bound_it_sets():
    """Every read-budget override the helper applies must be UNDONE at teardown.

    Non-vacuous at the pre-fix shape twice over: the helper took no
    ``monkeypatch`` (so this call is a ``TypeError``), and the mutant that keeps
    the new signature but assigns the bound directly leaves both singletons
    rewritten after ``undo()``, reddening the final assertion. This is the leak
    the pin above only describes structurally — the two process-global
    coordinators are shared by every later test, so a leaked 0.2s control-plane
    budget (this file's last override) changes their answers, not just their
    numbers.

    Ordering-independent on purpose: it snapshots whatever the bounds ARE
    rather than asserting they equal the module defaults, so it cannot itself
    become a test that only passes because of where pytest happened to start.
    """
    import tortoise.hosted_api as mod

    mp = pytest.MonkeyPatch()
    before = (mod._READY_PROBE._timeout, mod._CONTROL_PLANE_PROBE._timeout)
    try:
        _fresh_coordinators(mp, mod, ready_timeout=0.2, control_timeout=0.25)
        assert mod._READY_PROBE._timeout == 0.2, (
            "the helper did not apply the requested data-plane bound, so the "
            "restore half of this pin would pass vacuously"
        )
        assert mod._CONTROL_PLANE_PROBE._timeout == 0.25, (
            "the helper did not apply the requested control-plane bound"
        )
    finally:
        mp.undo()
    assert (mod._READY_PROBE._timeout,
            mod._CONTROL_PLANE_PROBE._timeout) == before, (
        "the helper's read-budget override survived teardown "
        f"({mod._READY_PROBE._timeout} / {mod._CONTROL_PLANE_PROBE._timeout} "
        f"instead of {before}) — `HealthProbe.reset()` does not touch "
        "`_timeout`, so this state leaks into every later test in the session"
    )
