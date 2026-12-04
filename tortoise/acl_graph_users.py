"""C4 (#2113): FalkorDB per-graph ACL users — defense-in-depth data boundary.

The empirical recipe (falkordb 4.20.4, 2026-09-01) implemented exactly:

    ACL SETUSER tenant_<gid> on ><pw> ~org_{tid}_{gid} \\
        +GRAPH.QUERY +GRAPH.RO_QUERY +PING

- ONE user per graph (username `tenant_<gid>` — gid is unique so usernames
  are unique). The key pattern is the graph's exact namespace
  (`org_{tid}_{gid}`, the shape registry ``_graph_create`` and supabase
  ``_provision_graph`` both derive) — NOT the research doc's ``~tenant_a``
  shorthand (that matched repro graphs literally named tenant_a).
- NEVER ``+@all`` / GRAPH.LIST / KEYS / SCAN / CONFIG / DEBUG / UDF / AUTH;
  ``%R~``/``%W~`` fine-grained perms are documented-but-broken (4.20.4) so
  read-only is command-level ``+GRAPH.RO_QUERY``.
- The default user must be password-secured (``nopass`` absent) — the layer
  is theater without it.
- ACL users are memory-only until ``aclfile`` + ``ACL SAVE`` (selfhost);
  every mutation issues ACL SAVE best-effort (a server without an aclfile
  errors — logged; true restart durability is a deployment config).

Layer posture: defense-in-depth BENEATH the app-layer spine (the app-layer
ownership/scope check is authoritative and works with ACL off). Fail-soft
contract: embedded redislite (no URI) and bare redis (no falkordb module)
no-op — never a single point of failure. A server-reachable SETUSER failure
raises :class:`AclLayerError` so the PROVISIONING mint (strict) rolls back
(no graph without its ACL user); standalone key mints to existing graphs are
fail-soft (the graph's user was created at graph-mint).

#8617 (owner decision, 2026-10-26): the per-graph user is NOT provisionable on
FalkorDB Cloud — no credential the app may hold carries ``+ACL`` there ("no
preset grants ``+ACL``", and ``ACL`` is not in the allowed-commands list), so
insisting on it blocked every hosted graph mint. The hosted lane therefore
DECLARES the layer unavailable (``TORTOISE_ACL_LAYER=off``, ``fly.toml``)
instead of discovering the refusal per mint; self-hosted/docker keep today's
behaviour (``strict``, the default).

Everything this module reports is a DISCRIMINATED :class:`AclProvisionResult`
— ``provisioned`` / ``absent`` (no server URI, bare redis, or down mid-op) /
``denied`` (a reachable server REFUSED the credential) / ``absent_by_design``
(the lane declares the layer off) — never a bare ``None`` a caller can read as
success. A refusal is :class:`AclLayerDenied`, deliberately NOT an
:class:`AclLayerError` subclass: a credential we are not allowed to use must
never roll back a hosted mint (ruling 3), while a real recipe failure on a
DECLARED-strict layer still does.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse

logger = logging.getLogger("tortoise.acl")

_SUPPORTED_URI_SCHEMES = {"docker", "redis", "rediss"}

#: The ONE setting that declares this deployment's ACL-layer posture (#8617).
#: ``off`` — the layer is not provisionable here (FalkorDB Cloud): never
#: attempt it, report ``absent_by_design``. ``best_effort`` — attempt it, never
#: roll a mint back on failure. ``strict`` (DEFAULT) — today's behaviour: a
#: reachable-but-failing layer raises and the provisioning mint rolls back.
ACL_LAYER_ENV = "TORTOISE_ACL_LAYER"
ACL_LAYER_MODES = ("off", "best_effort", "strict")
_ACL_LAYER_DEFAULT = "strict"

# The exact command allowlist — never widen without re-verifying key specs
# (GRAPH.LIST registers firstkey=0 → key-pattern ACL never applies, #2652).
# Denial is the -@all base the full-reset SETUSER composes (redis 8 adds
# -@all when commands are granted with no category); never add an explicit
# "deny" list here — a +prefixed entry would GRANT.
_GRAPH_COMMANDS = ("+GRAPH.QUERY", "+GRAPH.RO_QUERY", "+PING")


class AclLayerError(RuntimeError):
    """ACL create failed while the server is reachable — a real recipe failure
    (NOT a down layer: down/absent → fail-soft no-op, and NOT a permission
    refusal — see :class:`AclLayerDenied`). On a DECLARED-strict layer this is
    the one class the provisioning mint rolls back on."""


class AclLayerDenied(RuntimeError):
    """A REACHABLE server refused the credential (#8617).

    Deliberately NOT an :class:`AclLayerError` subclass: ``hosted_api``'s
    rollback arms are ``isinstance(e, AclLayerError)``, and the owner ruling
    (2026-10-26, issue #8617) is explicit that a hosted graph mint must NOT be
    rolled back because a user we are not allowed to create was not created.
    Keeping the types disjoint makes that a property of the type graph rather
    than of every call site remembering to special-case it.

    ``create_acl_user`` does not let this escape: it returns
    ``AclStatus.DENIED``, which the mint hook records and continues past."""


class AclStatus(StrEnum):
    """The discriminated outcome of :func:`create_acl_user` (#8617 ruling 4).

    The four states are REPORTED, never inferred: ``ABSENT`` (no server URI /
    bare redis / down mid-op) and ``ABSENT_BY_DESIGN`` (this lane declares the
    layer off) and ``DENIED`` (a reachable server refused the credential) are
    three different facts about the deployment, and an operator reading a
    reconcile report must be able to tell them apart.
    """

    PROVISIONED = "provisioned"
    ABSENT = "absent"
    DENIED = "denied"
    ABSENT_BY_DESIGN = "absent_by_design"


class FalkorProbe(StrEnum):
    """Four-state ``MODULE LIST``/capability probe (#8617).

    ``ABSENT`` — the server ANSWERED and has no graph module (bare redis):
    nothing to protect, a boundary. ``UNREACHABLE`` — the probe could not
    complete (down, timeout, connection reset): a TRANSIENT FAULT. Reporting it
    as "absent" *without a distinguishing reason* would certify an outage as a
    deployment fact — which is why this state exists (the caller still carries
    it as ``ABSENT`` + ``layer_down``). ``DENIED`` — the
    server ANSWERED and refused the probe: the credential lacks
    ``+MODULE|LIST``, which is a fact about the CREDENTIAL, not about the
    server. Conflating these was the silent-degradation class #8617 paid for.
    """

    PRESENT = "present"
    ABSENT = "absent"
    UNREACHABLE = "unreachable"
    DENIED = "denied"


# The absence REASONS (#10093). Each implies a DIFFERENT operator action: a
# boundary (`declared_off`, `no_graph_module`), a deployment fact (`no_uri`), a
# credential fault (`probe_denied`, `setuser_denied`) or an INCIDENT
# (`layer_down`, `probe_unreadable`). One number cannot say which.
#
# There are SEVEN, and they do not all land in the same counter. The reconcile
# report's ``absent_reasons`` histogram decomposes the ``absent`` STATUS, so
# ``no_uri`` / ``no_graph_module`` / ``layer_down`` reach it — and so do
# ``probe_unreadable`` and the ``unknown`` fallback, which exist precisely so a
# probe state with no mapping is a VISIBLE fault rather than a boundary.
# ``declared_off`` is counted in ``absent_by_design``; ``probe_denied`` and
# ``setuser_denied`` in ``denied``.
REASON_DECLARED_OFF = "declared_off"
REASON_NO_URI = "no_uri"
REASON_NO_GRAPH_MODULE = "no_graph_module"
REASON_PROBE_DENIED = "probe_denied"
REASON_LAYER_DOWN = "layer_down"
REASON_SETUSER_DENIED = "setuser_denied"
REASON_PROBE_UNREADABLE = "probe_unreadable"


@dataclass(frozen=True)
class AclProvisionResult:
    """What :func:`create_acl_user` achieved — a discriminated result, not a
    bare ``None`` (#8617 ruling 4). ``username``/``graph`` are always filled
    (they are derivable); ``password`` is set only when one was written."""

    status: AclStatus
    username: str | None = None
    password: str | None = None
    graph: str | None = None
    detail: str = ""
    reason: str = ""

    @property
    def provisioned(self) -> bool:
        return self.status is AclStatus.PROVISIONED


def layer_mode() -> str:
    """The DECLARED ACL-layer posture (#8617): ``off`` | ``best_effort`` |
    ``strict``.

    Default ``strict`` = the pre-#8617 behaviour, so nothing changes for a
    self-hosted deployment that never sets the variable. An unrecognised value
    warns and stays ``strict`` — a typo must not silently disarm the layer
    (silence is exactly the failure mode this issue is about)."""
    raw = (os.environ.get(ACL_LAYER_ENV) or "").strip().lower()
    if not raw:
        return _ACL_LAYER_DEFAULT
    if raw not in ACL_LAYER_MODES:
        logger.warning(
            "%s=%r is not one of %s — treating it as %r (#8617). Fix the "
            "setting: an unrecognised value must not silently disarm the "
            "per-graph ACL layer.", ACL_LAYER_ENV, raw,
            "/".join(ACL_LAYER_MODES), _ACL_LAYER_DEFAULT)
        return _ACL_LAYER_DEFAULT
    return raw


def layer_provisionable() -> bool:
    """False when this deployment DECLARES the ACL layer unavailable.

    #8617: on FalkorDB Cloud no credential the app may hold carries ``+ACL``,
    so the hosted lane declares ``off`` once (``fly.toml``) instead of
    discovering the refusal on every graph mint. Self-hosted and the docker
    test lane keep creating the user — nothing about that recipe changes."""
    return layer_mode() != "off"


def _is_permission_refusal(exc: BaseException) -> bool:
    """True when a redis ``ResponseError`` is an ACL/permission REFUSAL rather
    than a recipe/command error.

    redis-py surfaces an ACL denial as ``NOPERM this user has no permissions to
    run the '<cmd>' command`` (and, for a denied key, ``NOPERM ... to access a
    key``); the generic recipe failure (an unknown rule, a syntax error) says
    nothing about permissions and must stay an :class:`AclLayerError`."""
    msg = str(exc).lower()
    return "noperm" in msg or "no permissions" in msg


def _username_for(graph_id: str) -> str:
    """tenant_<gid> — gid is unique per graph (uuid/sha-derived), so the
    username is unique server-wide and derivable (drop needs no storage).
    Fail-closed charset guard: SETUSER/DELUSER rule args are space-split
    server-side, so a caller-supplied id carrying spaces/quotes/globs would
    be a rule-injection primitive — reject anything outside the safe id
    charset ([0-9A-Za-z_-]; ids in this codebase are hex or dash-ids)."""
    if not re.fullmatch(r"[0-9A-Za-z_-]+", graph_id):
        raise AclLayerError(
            f"refusing to build an ACL username from unsafe graph id "
            f"{graph_id!r} — ids must be [0-9A-Za-z_-].")
    return f"tenant_{graph_id}"


def _graph_namespace(org_id: str, graph_id: str, *,
                    declared: str | None = None) -> str:
    """The FalkorDB graph name the ACL pattern must match.

    ONE derivation of the locator (`tortoise.graph_identity`), used HERE first
    (#15138). ⛔ This docstring used to say it was "shared with the write path, the
    backup sweep and the storage meter", which is false and is the overclaim the
    runbook §7 item 1 also carried: `namespace_for` has exactly ONE production
    caller — this function — while the write path resolves through
    `supabase_control._graph_namespace_for`, the sweep's default pointer reads
    `organizations.graph_name` itself, and those seams share the module's
    *guards*, not its derivation. Unifying the call sites is §7.5's outstanding
    work, not a claim this module can make.

    Before this, the ACL DERIVED
    `org_{org_id}_{graph_id}` while the write path READ `graphs.namespace` — the
    two agree on every row this repo mints and disagree on a stored pre-#3543
    `team_{org_id}_{gid}` row, which `moved_default_namespace` states is still
    live for older graphs. On such a row the tenant's ACL user was confined to a
    graph holding nothing while the graph holding the data was ungoverned by it.

    ``declared`` is the row's own `namespace` when the caller already has it (the
    provisioning mint, `create_acl_user`): it WINS, because the writer opens the
    row's value and the ACL must govern the graph the writer opens. When it is
    absent or is not a legal locator for this tenant, the derivation is the
    historical `org_{org_id}_{graph_id}`.

    An id-shaped name is REFUSED at both ends (`graph_identity`'s guard): the
    pattern would otherwise grant a tenant access to a graph named by a
    control-plane ID, which is never a graph the product opens.
    """
    from tortoise.graph_identity import GraphIdentityError, namespace_for

    if not re.fullmatch(r"[0-9A-Za-z_-]+", org_id):
        raise AclLayerError(
            f"refusing to build an ACL pattern from unsafe team id "
            f"{org_id!r} — ids must be [0-9A-Za-z_-].")
    if not re.fullmatch(r"[0-9A-Za-z_-]+", graph_id or ""):
        raise AclLayerError(
            f"refusing to build an ACL username from unsafe graph id "
            f"{graph_id!r} — ids must be [0-9A-Za-z_-].")
    try:
        return namespace_for(org_id, graph_id, declared,
                             where="acl_graph_users")
    except GraphIdentityError as exc:
        raise AclLayerError(str(exc)) from exc


def _admin_client():
    """redis-py client to the FalkorDB server the app uses (TORTOISE_DB_URI
    admin creds). None when: no URI (embedded redislite), a hostless URI, or
    an unsupported scheme — every ACL fn then no-ops (fail-soft). Port-less
    URIs default to 16379 (the repo-wide convention — projection/session
    parsers; docker-compose maps 6379 for containers WITH the port).

    #7357 — built through ``guarded_client`` (the #6882 seam), so a transport
    failure on a role/ACL mutation carries the instance-outage note: the
    instance went away (a restart, an RDB reload, an OOM-kill), and for a
    mutating verb whether the command took effect is UNKNOWN — read the ACL
    state back before re-issuing it.

    THE SURFACE THAT GAINS THE NOTE IS THIS MODULE'S LOG LINE, NOT a
    caller-facing message: every ACL fn here is fail-soft and catches what the
    guarded channel raises (``except Exception`` → ``logger.warning(...)``, then
    ``False``/``None`` — see :func:`_setuser`, :func:`drop_acl_user`), so the
    noted exception is LOGGED and swallowed rather than returned to a caller,
    and an ``AclLayerError`` from a real ``ResponseError`` refusal is untouched
    and correctly carries no note (``is_instance_unavailable`` excludes it).
    What was missing before this seam is the mechanism class and the read-back
    instruction; the prefix this module already logged said "connection
    failure". A failure inside :func:`_falkordb_present` no longer vanishes:
    since #8617 a permission refusal there logs the refusal (it is the
    ``denied`` state, a fact about the credential), while an unreachable
    server answers ``unreachable`` and LOGS the outage — carried as ``absent``
    with ``reason=layer_down``, so an outage can never be mistaken for the
    ``no_graph_module`` boundary. The HEDGE arm is the one this
    channel gets, deliberately:
    every verb this module sends is non-Cypher (``MODULE LIST``, ``ACL GETUSER``/
    ``SETUSER``/``DELUSER``/``SAVE``), so ``_command_mutating`` has no statement
    to classify and answers ``None``. The ACL bearer commands are also not
    operator-guarded (no Cypher reaches the ``=~`` guard); the outage note is
    the whole gain.
    """
    uri = os.environ.get("TORTOISE_DB_URI")
    if not uri:
        return None
    scheme = uri.split("://", 1)[0]
    if scheme not in _SUPPORTED_URI_SCHEMES:
        return None
    parsed = urlparse(uri)
    if not parsed.hostname:
        return None
    import redis

    # #3039: decode userinfo through the single shared rule —
    # urlparse does NOT percent-decode, redis.Redis(...) does not either
    # (only redis.from_url does), so a raw read breaks auth silently.
    from tortoise.config import parse_uri_userinfo

    # #6882's ONE construction seam — see this function's docstring for the
    # #7357 half (the outage note) and why the guard's Cypher arm is inert here.
    from tortoise.cypher_guard import guarded_client

    # #3065: the socket bounds come from the product's ONE resolution point,
    # not from a pair of literals. The literals this replaces (3s connect /
    # 5s read) were bounded but KNOB-BLIND — `TORTOISE_DB_SOCKET_TIMEOUT`
    # never reached this client, which is the same defect one step milder.
    from tortoise.projection import _bounded_server_socket_kwargs
    username, password = parse_uri_userinfo(uri)
    return guarded_client(
        redis.Redis,
        host=parsed.hostname,
        port=parsed.port or 16379,
        username=username,
        password=password,
        ssl=(parsed.scheme == "rediss"),
        decode_responses=False,
        **_bounded_server_socket_kwargs(),
    )


def _falkordb_present(client) -> FalkorProbe:
    """Four-state capability probe (#8617, #10093): ``present`` / ``absent`` /
    ``unreachable`` / ``denied``.

    Bare redis (no falkordb module) has ACL but no graph commands — the
    per-graph layer is meaningless there (``absent``: nothing to protect). A
    server that could not be REACHED is ``unreachable`` — a transient fault
    about the SERVER, never a boundary. A server that ANSWERED with a
    permission refusal is ``denied``: a fact about the CREDENTIAL, and the
    FalkorDB Cloud shape. Only a ``present`` probe lets the caller attempt the
    SETUSER."""
    try:
        rows = client.execute_command("MODULE", "LIST") or []
    except Exception as e:
        if _is_permission_refusal(e):
            logger.warning(
                "MODULE LIST refused by the server (%s) — the ACL credential "
                "lacks +MODULE|LIST (#8617): %s", type(e).__name__, e)
            return FalkorProbe.DENIED
        # down/timeout/reset — fail-soft, never a SPOF, but NOT "absent": an
        # outage must not be reported as a deployment boundary (#10093).
        logger.warning("MODULE LIST could not complete (%s) — the server is "
                       "unreachable: %s", type(e).__name__, e)
        return FalkorProbe.UNREACHABLE
    tokens: list = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            tokens.append(row)
            continue
        for t in row:
            tokens.append(t)
    flat = b" ".join(
        t if isinstance(t, bytes) else str(t).encode()
        for t in tokens if t is not None
    )
    return FalkorProbe.PRESENT if b"graph" in flat else FalkorProbe.ABSENT


def _acl_save(client) -> None:
    """ACL SAVE after every mutation (selfhost persistence, R15). Best-effort:
    a server without an aclfile errors — logged, never fatal."""
    try:
        client.execute_command("ACL", "SAVE")
    except Exception as e:
        logger.warning("ACL SAVE failed (aclfile not configured?): %s", e)


def _parse_getuser(raw) -> tuple[list, list, list, list]:
    """Parse ACL GETUSER into (flags, keys, commands, passwords). Handles
    BOTH shapes: redis 8 returns a LABELED form
    (``[flags, [...], passwords, [...], commands, ..., keys, ...]``) while
    RESP2 flat tokens (``~...``/``+...``/#hash/flags) also occur — labels win
    when present."""
    flags: list = []
    keys: list = []
    commands: list = []
    passwords: list = []

    def _expand(v: bytes) -> None:
        """redis 8 returns the ACL rule as ONE selector string
        ("-@all +graph.query +graph.ro_query +ping"); older RESP2 returns
        one token per rule. Split space-separated tokens and normalize to
        lowercase rule names so consumers compare version-stably."""
        for piece in v.decode().split():
            piece = piece.lower()
            if piece.startswith("~"):
                keys.append(piece)
            elif piece.startswith(("+", "-", "@")):
                commands.append(piece)
            elif piece.startswith("#"):
                passwords.append(piece)
            else:
                flags.append(piece)

    if isinstance(raw, dict):
        for label, val in raw.items():
            vals = val if isinstance(val, (list, tuple)) else [val]
            for v in vals:
                if not isinstance(v, bytes):
                    continue
                if label in (b"keys", b"commands"):
                    _expand(v)
                elif label == b"flags":
                    flags.append(v.decode())
                elif label == b"passwords":
                    passwords.append(v.decode())
        return flags, keys, commands, passwords
    if raw and isinstance(raw[0], bytes) and raw[0] in (
            b"flags", b"passwords", b"commands", b"keys"):
        it = iter(raw)
        for label in it:
            val = next(it, None)
            vals = val if isinstance(val, (list, tuple)) else [val]
            for v in vals:
                if not isinstance(v, bytes):
                    continue
                if label == b"flags":
                    flags.append(v.decode())
                elif label == b"passwords":
                    passwords.append(v.decode())
                else:  # keys / commands — may be a rule string
                    _expand(v)
        return flags, keys, commands, passwords
    for token in raw or []:
        if isinstance(token, bytes):
            _expand(token)
    return flags, keys, commands, passwords


def _ensure_default_user_secured(client) -> None:
    """Refuse to create ACL users while the default user is open (nopass) —
    the layer is theater without a secured default (epic §5.1)."""
    try:
        raw = client.execute_command("ACL", "GETUSER", "default")
    except Exception:
        # GETUSER unsupported/down — fail-soft (the SETUSER below will surface
        # a real server problem).
        return
    flags, _keys, _cmds, passwords = _parse_getuser(raw)
    if b"nopass" in {f.encode() for f in flags} and not passwords:
        raise AclLayerError(
            "default ACL user is open (nopass) — per-graph ACL users are "
            "theater without a secured default. Set a password/requirepass "
            "first.")


def _registry_store_credential(org_id: str, graph_id: str,
                               username: str, password: str) -> None:
    """Persist {username, password} on the registry Graph node (D4). The key
    itself never carries the FalkorDB password — the app resolves it
    server-side (C5 consumes via credential_for_graph). Best-effort: a store
    failure degrades the mapping (user still exists — defense-in-depth
    intact), never raises. Supabase mode: storage deferred to C5 (hosted
    platform manages DB users out-of-band)."""
    try:
        from tortoise.supabase_control import is_supabase_enabled
        if is_supabase_enabled():
            return  # C5 hosted seam reads the cloud API (D4 deferral)
        from tortoise.hosted_api import _make_sdk
        sdk = _make_sdk(namespace="registry")
        sdk._get_registry().query(
            "MATCH (g:Graph {id:$gid, org_id:$tid}) "
            "SET g.acl_user=$u, g.acl_pass=$p",
            params={"gid": graph_id, "tid": org_id, "u": username,
                    "p": password},
        )
    except Exception as e:
        logger.warning(
            "ACL credential store failed for graph %s (user exists; mapping "
            "degrades — C5 reads absence fail-closed): %s", graph_id, e)


def _stored_acl_password(org_id: str, graph_id: str) -> str | None:
    """Reuse a previously stored password when the user already exists —
    an idempotent re-run must not invalidate a stored credential (crash
    between SETUSER and store)."""
    try:
        from tortoise.supabase_control import is_supabase_enabled
        if is_supabase_enabled():
            return None
        from tortoise.hosted_api import _make_sdk
        sdk = _make_sdk(namespace="registry")
        rows = sdk._get_registry().query(
            "MATCH (g:Graph {id:$gid, org_id:$tid}) RETURN g.acl_pass",
            params={"gid": graph_id, "tid": org_id},
        ).result_set
        return rows[0][0] if rows and rows[0][0] else None
    except Exception:
        return None


def _user_exists_on(client, username: str) -> bool:
    """True when the tenant user is already configured on the server."""
    try:
        raw = client.execute_command("ACL", "GETUSER", username)
        return bool(raw)
    except Exception:
        return False


def create_acl_user(graph_id: str, org_id: str, *,
                    namespace: str | None = None) -> AclProvisionResult:
    """Create/upsert the per-graph ACL user (hardened recipe, D1).

    Returns an :class:`AclProvisionResult` — ``provisioned`` /
    ``absent_by_design`` / ``absent`` / ``denied`` (#8617 ruling 4). There is no
    ``None`` return any more: the caller cannot mistake an absence for a
    success by omission.

    ``absent_by_design`` is DECLARED (``TORTOISE_ACL_LAYER=off``) and short-
    circuits BEFORE any server contact, so the hosted lane does not rediscover
    the Cloud refusal on every mint. ``absent`` covers no URI / bare redis /
    a connection failure mid-op (fail-soft, never a SPOF). ``denied`` means a
    reachable server refused the credential — it is REPORTED, and it never
    raises: ruling 3 forbids rolling back a hosted mint for a user we are not
    allowed to create. A real recipe failure (:class:`AclLayerError`) still
    raises, and the provisioning mint rolls back when the layer is declared
    strict.

    ONE live secret per graph + exact command/key state (second-model
    S2/S3): _setuser issues a FULL ``reset`` before rebuilding, so every
    upsert heals drift AND leaves exactly one password (re-asserting the
    same stored secret is churn-free). Registry mode reuses the stored
    password when present; a fresh one is generated otherwise (the reset
    kills any orphaned prior secret — no ``>``-append accumulation).
    Supabase/hosted mode is create-once: further mints no-op when the user
    exists and report ``provisioned`` with ``password: None`` (INTENTIONAL —
    the hosted credential story is C5's / the platform manages DB users;
    per-mint throwaway secrets would accumulate live, never-revoked
    credentials; the STATUS is what callers read, never the password's
    presence).
    """
    # The id guards run FIRST: they are fail-closed whatever the declared
    # posture (a rule-injection primitive is refused, not silently skipped).
    username = _username_for(graph_id)
    # `namespace` is the graph row's OWN `graphs.namespace` when the caller has
    # it (the provisioning mint does) — see `_graph_namespace`. Passing it is what
    # makes the ACL govern the graph the WRITER opens rather than one derived from
    # the ids (#15138); omitting it keeps every existing call site's behaviour.
    graph_name = _graph_namespace(org_id, graph_id, declared=namespace)
    if not layer_provisionable():
        return AclProvisionResult(
            status=AclStatus.ABSENT_BY_DESIGN, username=username,
            graph=graph_name, reason=REASON_DECLARED_OFF,
            detail=(f"{ACL_LAYER_ENV}={layer_mode()} — the per-graph ACL "
                    "layer is declared unavailable in this deployment "
                    "(#8617: FalkorDB Cloud grants no credential +ACL)"))
    client = _admin_client()
    if client is None:
        return AclProvisionResult(
            status=AclStatus.ABSENT, username=username, graph=graph_name,
            reason=REASON_NO_URI,
            detail="no server URI (embedded store) — no ACL layer to write")
    probe = _falkordb_present(client)
    if probe is not FalkorProbe.PRESENT:
        if probe is FalkorProbe.DENIED:
            status, reason = AclStatus.DENIED, REASON_PROBE_DENIED
        elif probe is FalkorProbe.UNREACHABLE:
            status, reason = AclStatus.ABSENT, REASON_LAYER_DOWN
        elif probe is FalkorProbe.ABSENT:
            status, reason = AclStatus.ABSENT, REASON_NO_GRAPH_MODULE
        else:  # a probe state added later with no mapping — pinned by a test
            # NEVER fall through to "bare redis, nothing to protect": a state we
            # cannot classify is an UNREADABLE probe, not a boundary. This arm
            # exists so the next enum member cannot silently become the boundary
            # this whole change is about (#10093 review).
            status, reason = AclStatus.ABSENT, REASON_PROBE_UNREADABLE
        detail = {
            FalkorProbe.DENIED: "MODULE LIST refused — the credential cannot "
                                "read the server's capability",
            FalkorProbe.UNREACHABLE: "the server could not be reached mid-op",
            FalkorProbe.ABSENT: "server has no graph module (bare redis)",
        }.get(probe, "the probe returned an unrecognised state")
        return AclProvisionResult(
            status=status, username=username, graph=graph_name, reason=reason,
            detail=detail)
    _ensure_default_user_secured(client)
    from tortoise.supabase_control import is_supabase_enabled
    if is_supabase_enabled():
        if _user_exists_on(client, username):
            # create-once: no per-mint password churn (hosted defers the
            # credential story to C5 — the platform manages DB users).
            return AclProvisionResult(
                status=AclStatus.PROVISIONED, username=username,
                password=None, graph=graph_name)
        password = os.urandom(24).hex()
        return _setuser_result(client, username, graph_name, password,
                               store=None)
    # Registry (selfhost) mode: reuse the stored password when present (the
    # full-reset upsert keeps ONE live secret either way — no exists-read
    # TOCTOU, no append churn).
    stored = _stored_acl_password(org_id, graph_id)
    password = stored if stored is not None else os.urandom(24).hex()
    return _setuser_result(
        client, username, graph_name, password,
        store=lambda: _registry_store_credential(org_id, graph_id, username,
                                                 password))


def _setuser_result(client, username: str, graph_name: str, password: str,
                    *, store) -> AclProvisionResult:
    """Run the SETUSER and translate its three outcomes into the result.

    ``denied`` and ``absent`` are RECORDED (they do not raise); a real recipe
    failure still raises :class:`AclLayerError`. ``store`` (the credential
    persistence step) runs only on success — a refused user has no credential
    to store."""
    try:
        ok = _setuser(client, username, graph_name, password)
    except AclLayerDenied as e:
        return AclProvisionResult(status=AclStatus.DENIED, username=username,
                                  graph=graph_name,
                                  reason=REASON_SETUSER_DENIED, detail=str(e))
    if not ok:
        return AclProvisionResult(
            status=AclStatus.ABSENT, username=username, graph=graph_name,
            reason=REASON_LAYER_DOWN,
            detail="connection failure mid-op — the ACL layer went away")
    if store is not None:
        store()
    _acl_save(client)
    return AclProvisionResult(status=AclStatus.PROVISIONED, username=username,
                              password=password, graph=graph_name)


def _setuser(client, username: str, graph_name: str, password: str) -> bool:
    """Issue ACL SETUSER as a FULL RESET to the exact hardened state
    (second-model S2/S3): ``reset`` clears every prior rule (passwords,
    keys, commands, channels, on/off) so an existing user with a broader
    grant (manual admin fix, old recipe, drift) is HEALED — SETUSER would
    otherwise ACCUMULATE ``~``/``+`` rules and ``+@all``/allkeys would
    silently persist. ``reset`` also guarantees ONE live secret
    unconditionally: re-asserting the same stored password is churn-free
    (same single secret).

    Returns True on success. A server-side ResponseError SPLITS (#8617):
    a permission refusal raises :class:`AclLayerDenied` (recorded, never a
    rollback — ruling 3), any other recipe failure raises
    :class:`AclLayerError` (the strict provisioning caller rolls back).
    Connection/timeout failures log + return False (layer-down mid-op is
    fail-soft — never a SPOF, D3)."""
    cmd = ["ACL", "SETUSER", username, "reset", "on", f">{password}",
           f"~{graph_name}", *_GRAPH_COMMANDS]
    import redis as redis_py
    try:
        client.execute_command(*cmd)
    except redis_py.ResponseError as e:
        if _is_permission_refusal(e):
            raise AclLayerDenied(
                f"ACL SETUSER refused for graph {graph_name} "
                f"(user={username}) — the credential is not allowed to manage "
                f"ACL users: {e}") from e
        raise AclLayerError(
            f"ACL SETUSER failed for graph {graph_name} (user={username}): "
            f"{e}") from e
    except Exception as e:
        logger.warning(
            "ACL SETUSER connection failure for %s (fail-soft, layer down "
            "mid-op): %s", username, e)
        return False
    return True


def drop_acl_user(graph_id: str) -> None:
    """Drop the per-graph ACL user on graph delete (E2E-8). Username is
    derivable (tenant_<gid>) — no storage read needed (the delete flow
    tombstones the row/node before this fires). Best-effort: a committed
    delete never 500s on a drop failure."""
    client = _admin_client()
    if client is None:
        return
    username = _username_for(graph_id)
    try:
        client.execute_command("ACL", "DELUSER", username)
        _acl_save(client)
    except Exception as e:
        logger.warning("ACL DELUSER failed for %s (best-effort on delete): %s",
                       username, e)


def acl_user_config(graph_id: str) -> dict | None:
    """Config-inspection helper (E2E-1 / tests): ACL GETUSER parsed into
    {username, flags, keys, commands} or None when absent/layer-down."""
    client = _admin_client()
    if client is None:
        return None
    username = _username_for(graph_id)
    try:
        raw = client.execute_command("ACL", "GETUSER", username)
    except Exception:
        return None
    if not raw:
        return None
    flags, keys, commands, _passwords = _parse_getuser(raw)
    return {"username": username, "flags": flags,
            "keys": keys, "commands": commands}


def acl_user_exists(graph_id: str) -> bool:
    """True when the tenant user exists on the server (tests / drop checks)."""
    cfg = acl_user_config(graph_id)
    return cfg is not None


def credential_for_graph(org_id: str, graph_id: str) -> dict | None:
    """C5 seam — the app-layer resolution reads {username, password, graph}
    server-side from the registry node (the per-graph key never carries the
    FalkorDB password). Returns None when unprovisioned/storage-absent
    (C5 reads absence fail-closed).

    ⛔ The `graph` this answers must be the name the ACL USER is scoped to, which
    since #15138 is the row's own `namespace` (`_graph_namespace(..., declared=…)`)
    — not the derivation. It used to derive unconditionally, so on a stored
    pre-#3543 `team_{org_id}_{gid}` row it would hand out a credential for a graph
    the mint no longer governs. Latent rather than live (no caller today), but a
    seam that answers a different name from the one its own module scopes is the
    exact disagreement this PR removes, so it is fixed rather than noted.
    """
    try:
        from tortoise.supabase_control import is_supabase_enabled
        if is_supabase_enabled():
            return None  # hosted storage deferred (D4)
        from tortoise.hosted_api import _make_sdk
        sdk = _make_sdk(namespace="registry")
        rows = sdk._get_registry().query(
            "MATCH (g:Graph {id:$gid, org_id:$tid}) "
            "RETURN g.acl_user, g.acl_pass, g.namespace",
            params={"gid": graph_id, "tid": org_id},
        ).result_set
        if not rows or not rows[0][0]:
            return None
        # A node without a `namespace` property answers null here, which the
        # resolver treats as "nothing declared" and falls back to the derivation —
        # the pre-#15138 behaviour, never worse.
        declared = rows[0][2] if len(rows[0]) > 2 else None
        return {"username": rows[0][0], "password": rows[0][1],
                "graph": _graph_namespace(org_id, graph_id, declared=declared)}
    except Exception:
        return None
