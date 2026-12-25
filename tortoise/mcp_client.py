"""Tortoise MCP client (#338 T2.1).

Thin wrapper over fastmcp's built-in client (StreamableHttpTransport) — zero new
third-party deps. Connects to a Tortoise daemon (self-host
http://localhost:8000/mcp or hosted endpoint) and calls the registry tool surface
(tool_registry #510, single source of truth).

Sync wrappers over fastmcp's async API via asyncio.run() — script callers
(e.g. the minutes bridge) stay synchronous.

Graceful degradation: availability/status never raise — a down daemon
reports "tortoise_unavailable" so script callers skip cleanly.

⛔ THE BEARER CREDENTIAL IS RESOLVED PER REQUEST (#10605), never at import time
and never once per client. A credential captured at construction or start-up is
sent forever: a long-lived process keeps replaying the value it happened to hold
when it was built, so a rotated, refreshed, or later-added key never reaches the
wire — and the failure looks intermittent because it only reproduces on sessions
old enough. `_BearerProvider.auth_flow()` reads the live environment and the
stored credential file on EVERY request, which is the shape the MCP SDKs converge
on (a `token()`/`auth_flow` provider callback, not a captured string).

WHICH LEG IS ACTUALLY LIVE, stated rather than implied: re-reading the
environment helps a process that sets its own `os.environ` after import (a
notebook, a CLI that logs in mid-run); it cannot observe a value exported in some
other shell, and a CHILD process (the bridge) inherits a snapshot. The
genuinely rotatable source is therefore the stored credential file, which is why
both legs exist and why the file leg is what a long-running daemon rotates.

A BLANK credential is "no credential", never an empty header: the pre-fix
`BearerAuth(_api_key())` turned a whitespace value into `Authorization: Bearer `,
which a server can only reject as "invalid or missing Bearer token" — a message
that points the reader at the SERVER's auth policy when the fault is the
CLIENT's empty value. Now a blank value sends no header at all, and if the
endpoint then rejects the call as unauthenticated, the client raises
`MCPKeyEmptyError` (code `MCP-KEY-EMPTY`) naming every source it read. That is
the difference between "your key is wrong" and "your client has no key".

Seeds #526 (thin driver package — this client is the future pip surface).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib import error as _urlerror
from urllib import parse as _urlparse
from urllib import request as _urlrequest
from urllib.parse import urlsplit

from tortoise import credential_store as _credential_store
from tortoise import project_routing as _project_routing

#: The httpx fork `_BearerProvider` must subclass — the one the INSTALLED fastmcp
#: validates `Client(auth=…)` against. MCP SDK v2 / fastmcp 4 moved its transports
#: to `httpx2` (a top-level fork, `httpx2.Auth is not httpx.Auth`), and passing an
#: `httpx.Auth` to it is refused by the fork's own constructor:
#: `RuntimeError: Client failed to connect: Invalid "auth" argument: <…_BearerProvider
#: object at 0x…>` — every credentialed client died before its first request. The
#: fallback keeps this module importable on a box that has `httpx` but no fastmcp
#: (the graceful-degradation property `_client()` documents), where no client is
#: ever built and the base class therefore never has to match anything.
#:
#: ⛔ Do NOT "simplify" this back to a bare `import httpx`: the two `Auth` classes
#: are unrelated types, and the mismatch does not surface at import time — only on
#: the first connect, as a transport error that reads like a credential problem.
try:
    import httpx2 as _client_httpx
except ImportError:  # pragma: no cover — fastmcp-absent scripts, see above
    import httpx as _client_httpx

from tortoise.status_vocabulary import STATUS_UNCONFIGURED

_logger = logging.getLogger(__name__)

_DEFAULT_URL = "http://localhost:8000/mcp"

#: The driver's own word for "the endpoint could not be reached at all". Kept as
#: a literal (not a `status_vocabulary` term): it is the pre-#3805 word the
#: driver has always emitted, and `status_vocabulary.resolve(word,
#: configured=…)` is what translates it. Only the credential-less REFUSAL is
#: reported as the recorded `unconfigured` term — a set-up gap, not an outage.
_UNAVAILABLE = "tortoise_unavailable"

#: Env names a credential may arrive through, in precedence order.
#:
#: `TORTOISE_API_KEY` is canonical (#1708 D1). `TORTOISE_MCP_API_KEY` is the
#: fleet-environment alias recorded on #5200, where the mismatch between the two
#: names made a `.mcp.json` header expand to an EMPTY bearer **while a valid key
#: was present** — the same empty-Bearer class as #10605, reached by a different
#: route. Reading both here means a box that exports either one works, instead
#: of reproducing that trap in the client.
_ENV_KEY_NAMES: tuple[str, ...] = ("TORTOISE_API_KEY", "TORTOISE_MCP_API_KEY")

#: Substrings that identify a server-side auth rejection. Deliberately broad:
#: fastmcp surfaces a 401 as `httpx.HTTPStatusError` in some paths and as a
#: `RuntimeError("Client failed to connect: … 401 …")` in others, and the
#: consequence of missing one is exactly the misleading message this module
#: exists to remove.
_AUTH_REJECTION_RE = re.compile(r"\b40[13]\b|unauthorized|invalid or missing bearer", re.IGNORECASE)

#: A URL embedded in a failure's own text. Stripped BEFORE `_AUTH_REJECTION_RE`
#: runs, because a status code is a DELIMITED token and a path segment is not:
#: `… for url 'http://h:9/401/mcp'` (any non-auth HTTP status, a proxy message, a
#: transport error that names its target) matched the `40[13]` arm and turned an
#: unreachable or mis-addressed endpoint into the credential-less refusal —
#: "add a key" for a request that never got as far as a credential decision.
#: That is the #3805 inversion this module exists to remove, in the other
#: direction (an outage reported as a set-up gap). The scheme is required on
#: purpose: an httpx status/transport error carries a fully-spelled URL, while
#: stripping bare `host:port` would also eat the legitimate `status:401` form.
_URL_IN_ERROR_RE = re.compile(r"\b[a-z][a-z0-9+.\-]*://\S+", re.IGNORECASE)


def _is_auth_rejection(text: str) -> bool:
    """Does this failure text carry a server-side auth rejection?

    One owner for both classifiers (`_raise_if_credential_was_missing` and
    `_classify_failure`), so the URL strip cannot be applied to one and forgotten
    in the other — two owners drifting is how the same text got classified two
    ways.
    """
    return bool(_AUTH_REJECTION_RE.search(_URL_IN_ERROR_RE.sub("<url>", text)))

#: an SDK that REFUSES to follow a cross-origin redirect instead of following it
#: and letting httpx strip the header: `Redirect to <url> not followed; use that
#: URL as the endpoint if it is the intended server`. Two MCP SDK versions this
#: repo runs against (1.29 follows, 1.30 refuses) reach the SAME operator problem
#: by different routes, so both must classify to the same named refusal —
#: otherwise a version bump silently turns a set-up gap back into an outage.
#:
#: Anchor on the DISCRIMINATOR (`; use that URL as the endpoint`), never on the
#: shared prefix: the same SDK function has a second refusal, `not followed: it
#: would downgrade this HTTPS endpoint to plain HTTP`, whose own remedy is the
#: OPPOSITE one ("use https, or fix the proxy settings"). A prefix-only match
#: swallowed it and told the operator to send the bearer over cleartext.
_REDIRECT_REFUSED_RE = re.compile(
    r"redirect to (\S+?) not followed; use that URL as the endpoint",
    re.IGNORECASE,
)

REFUSAL_CODE = "MCP-KEY-EMPTY"

#: the port a URL means when it names none, per scheme (`_same_endpoint`).
_DEFAULT_PORTS = {"http": 80, "https": 443}


def redact(text: str, key: str | None) -> str:
    """Remove a credential VALUE from text that came from OUTSIDE this process.

    A server is free to echo what it rejected (`key tt_… is invalid`), and this
    module quotes server text into refusals the harness logs. Quoting is right —
    it is the evidence — but the VALUE must never travel with it: the refusal is
    not a place a credential may leak into a transcript, a CI log or a file.
    """
    if not key:
        return text
    return text.replace(key, "<redacted>")


def _redact_known(text: str, sent: Connection | None = None) -> str:
    """Redact every credential VALUE this process knows, not just the one sent.

    A refusal is built from SERVER text, and the server echoes whatever it was
    given — but the credential that answers a request is not always the one a
    caller holds in hand: a request can go out bare (a pure keyless endpoint, or a
    withheld co-source credential) while THIS process still knows a value from the
    environment, the store, or a previous request. Redacting only `sent.key` left
    a server-echoed value printed verbatim on exactly those paths.
    """
    keys: list[str] = []
    for connection in (sent, _LAST_SENT[0]):
        if connection is not None and connection.key:
            keys.append(connection.key)
    with contextlib.suppress(Exception):
        # A store read can fail (absent, unreadable, corrupt); that must not turn a
        # refusal into a different exception on the failure path.
        live = resolve_connection().key
        if live:
            keys.append(live)
    for key in dict.fromkeys(keys):
        text = redact(text, key)
    return text

#: credential stores already warned about (#5109) — one line per process.
_WARNED_READABLE_STORES: set[str] = set()

#: Stores already reported as repo-committed, so the per-request path prints the
#: line once instead of on every MCP call.
_WARNED_TRACKED_STORES: set[str] = set()

#: one-off operator warnings already emitted, keyed by topic — never repeated.
_WARNED_TOPICS: set[str] = set()

#: provenance of the most recent request this process made. Used ONLY as a
#: redaction fallback by `describe_failure`: a caller that prints an error after
#: a rotation must still strip the key that was actually on the wire.
_LAST_SENT: list[Connection | None] = [None]


def _warn_once(topic: str, message: str) -> None:
    """Write a one-off operator warning to stderr (never raises, never repeats).

    Routed through `_warn`, not `print`: this writer is the one behind
    `_announce_withheld`, which runs AFTER a successful request on both public
    paths (`_run_guarded` and `_GuardedClient.__aexit__`). An unguarded write
    there does not merely lose a diagnostic — it turns a result the client
    already holds into a `BrokenPipeError`, and `status()`'s broad `except`
    converts a probe that SUCCEEDED into `tortoise_unavailable`.
    """
    if topic in _WARNED_TOPICS:
        return
    _WARNED_TOPICS.add(topic)
    _warn(f"[tortoise-mcp] {message}")


class MCPCredentialHostMismatchError(RuntimeError):
    """A credential exists, but it belongs to a DIFFERENT host than this client's.

    Raised instead of putting the header on the wire. Co-source (#2369 D1.1) ties
    a stored credential to its endpoint, and a client object fixes its endpoint at
    construction; when the two disagree the credential does not apply to THIS
    request, and sending it would hand it to a host chosen by whatever set the
    environment. Callers branch on `.code`
    (`"MCP-CREDENTIAL-HOST-MISMATCH"`).
    """

    code = "MCP-CREDENTIAL-HOST-MISMATCH"


class MCPCredentialNotCarriedError(RuntimeError):
    """A credential resolved, but the request that failed carried NONE.

    httpx strips `Authorization` when a redirect changes the origin, and fastmcp
    follows redirects (the `/mcp` → `/mcp/` hop needs it — #2864). So a 401 from
    the redirect TARGET answers a request that never had the header, and reporting
    it as a value fault sends the operator to rotate a key that was never on the
    wire — the #10605 misdirection, mirrored. An SDK that refuses the redirect
    outright (#10605's CI measured mcp 1.30 doing that where 1.29 followed) lands
    here too, with one deliberate difference in the message: there the credential
    DID reach the first endpoint and what would go bare is the declined hop, so
    the refusal says that instead of claiming nothing was ever sent. Callers
    branch on `.code` (`"MCP-CREDENTIAL-NOT-CARRIED"`); `status()` maps it to
    `unconfigured`, because a redirect hop is a set-up fact, not an outage.
    """

    code = "MCP-CREDENTIAL-NOT-CARRIED"


class MCPKeyEmptyError(RuntimeError):
    """No MCP credential resolved, and the endpoint refused the request.

    Raised INSTEAD of forwarding the server's `Unauthorized: invalid or missing
    Bearer token`, which is accurate and useless: it blames the credential's
    VALUE when the client never had one to send. Callers branch on `.code`
    (`"MCP-KEY-EMPTY"`); the message names every source that was read.
    """

    code = REFUSAL_CODE


class MCPConnectionDeniedError(RuntimeError):
    """Fail-closed refusal produced by credential/routing resolution itself.

    Returned on the `Connection` (never raised by `resolve_connection`, which
    keeps its never-raise contract) and raised at the send boundary instead of
    sending a request with the wrong org/host/credential.
    """

    code = "MCP-CREDENTIAL-DENIED"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class MCPProjectTrustError(MCPConnectionDeniedError):
    """A repo `.tortoise.json` selected an org the checkout is not trusted for."""

    code = "MCP-PROJECT-UNTRUSTED"


class MCPOAuthError(MCPConnectionDeniedError):
    """A stored OAuth credential could not be used (terminal/expired)."""

    code = "MCP-OAUTH-UNAVAILABLE"


class MCPOAuthTransientError(MCPConnectionDeniedError):
    """OAuth refresh failed transiently — an outage, not an unconfigured client."""

    code = "MCP-OAUTH-REFRESH"


_DENIAL_CODE_RE = re.compile(r"\b(MCP-(?:PROJECT-UNTRUSTED|OAUTH-[A-Z-]+|CREDENTIAL-[A-Z-]+)):")


def _denial_error_from_text(text: str) -> MCPConnectionDeniedError | None:
    """Recover a named denial from a transport wrapper (fastmcp re-wraps)."""
    match = _DENIAL_CODE_RE.search(text or "")
    if not match:
        return None
    code = match.group(1)
    if code == MCPProjectTrustError.code:
        return MCPProjectTrustError(text, code)
    if code == MCPOAuthTransientError.code:
        return MCPOAuthTransientError(text, code)
    if code.startswith("MCP-OAUTH"):
        return MCPOAuthError(text, code)
    return MCPConnectionDeniedError(text, code)


@dataclass(frozen=True)
class Connection:
    """The endpoint and the credential, resolved as ONE identity.

    `url` and `key` are resolved TOGETHER on purpose (#2369 D1.1 co-source): a
    stored key's endpoint comes from the same file (or the built-in default), so
    a repo- or environment-supplied URL can never redirect a stored credential to
    a host of its choosing. `sources` names every source that was read, in order,
    so a refusal can be specific instead of saying "missing".

    `key` is excluded from `repr()`: a dataclass's generated repr renders every
    field, so one `logger.info(connection)`, one `print(conn)` or one traceback
    frame that includes the object would put a live Bearer credential in a log
    line, a transcript, or a CI artifact. The value stays a readable ATTRIBUTE
    (`connection.key` is what `_redact_known` and the bridge's `_headers` use),
    it is only the IMPLICIT rendering that must not carry it.
    """

    url: str
    key: str | None = field(repr=False)
    source: str | None
    sources: tuple[str, ...]
    #: whether an ENDPOINT was DECLARED — by `TORTOISE_MCP_URL`, or by a store's
    #: `api_url`. `url` is always populated, because the built-in default is a
    #: FALLBACK rather than a configuration; a caller that must tell "configured
    #: but down" from "never set up" (#3805) needs this flag, since "a URL
    #: resolves" cannot answer it.
    declared: bool = False
    #: where the CREDENTIAL came from: `"env"` (one of `_ENV_KEY_NAMES`) or
    #: `"store"` (a credential file); `None` when no credential resolved. Its own
    #: field rather than something parsed out of `source` (an env var name vs a
    #: file path), because whether the credential CLAIMS `url` turns on it: a
    #: store key always does — the file supplies both halves (#2369 D1.1), its
    #: `api_url` or the built-in default when it records none — while an env key
    #: claims a host only when `TORTOISE_MCP_URL` supplied one. A URL-less env
    #: key's `url` is the built-in FALLBACK, not a host anyone named, so it
    #: follows the client's endpoint instead of being withheld from every
    #: non-default one (#10795).
    key_source: Literal["env", "store", "credential_command"] | None = None
    #: Which credential family resolved this connection (#17318): api_key,
    #: oauth (oat_ stored via credential_store) or credential_command.
    credential_kind: Literal["api_key", "oauth", "credential_command"] | None = None
    #: Selected organization (routing org, trusted project binding, or OAuth org).
    org_id: str | None = None
    #: Verified org name from the credential store/OAuth record when known.
    org_name: str | None = None
    #: Secret-less routing headers from the nearest `.tortoise.json` (order-stable).
    routing_headers: tuple[tuple[str, str], ...] = ()
    routing_path: str | None = None
    #: Write graph from project routing (only an explicit non-null write_graph).
    project_graph: str | None = None
    #: Read graph from project routing (only a lone non-wildcard read_graphs entry).
    project_read_graph: str | None = None
    #: Normalized API base (without /mcp) for the connection when known.
    api_url: str | None = None
    #: OAuth expiry epoch seconds, when the credential is an OAuth access token.
    expires_at: float | None = None
    #: Fail-closed denial from resolution (never a credential value).
    denial: str | None = field(default=None, repr=False)
    denial_code: str | None = None

    def identity_hash(self) -> str:
        """Stable non-secret hash of the endpoint + principal identity.

        The bridge resets Mcp-Session-Id / MCP-Protocol-Version whenever this
        changes so a session handle never crosses endpoints or principals.
        """
        digest = hashlib.sha256()
        fields = (
            self.url or "",
            self.source or "",
            self.key or "",
            self.org_id or "",
            self.credential_kind or "",
            repr(self.routing_headers),
        )
        for value in fields:
            digest.update(value.encode("utf-8", "replace"))
            digest.update(b"\0")
        return digest.hexdigest()

    def raise_if_denied(self) -> None:
        if not self.denial:
            return
        code = self.denial_code or "MCP-CREDENTIAL-DENIED"
        if code == MCPProjectTrustError.code:
            raise MCPProjectTrustError(self.denial, code)
        if code == MCPOAuthTransientError.code:
            raise MCPOAuthTransientError(self.denial, code)
        if code.startswith("MCP-OAUTH"):
            raise MCPOAuthError(self.denial, code)
        raise MCPConnectionDeniedError(self.denial, code)

    def owns_endpoint(self) -> bool:
        """Does this credential's own source claim the host `url` names?

        The question `_BearerProvider.auth_flow` withholds on: a credential whose
        source named NO host (a URL-less env key) is not a host claim, so a client
        built for a non-default endpoint still holds the key that serves it
        (#10795). A store-sourced key always claims its endpoint — the file
        supplies both halves (#2369 D1.1), falling back to the built-in default
        when it records no `api_url` — and an env key claims one when
        `TORTOISE_MCP_URL` supplied it.
        """
        return self.declared or self.key_source == "store"


def _read_git_path(file: Path, prefix: bytes = b"") -> Path | None:
    """Read a single path from a regular Git metadata file."""
    if not stat.S_ISREG(file.lstat().st_mode):
        return None
    with file.open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192 or not raw.startswith(prefix):
        return None
    value = raw[len(prefix):].rstrip(b"\r\n")
    if not value or any(char in value for char in (b"\0", b"\r", b"\n")):
        return None
    return Path(os.fsdecode(value))


def _checkout_roots(cwd: Path) -> Iterator[Path]:
    """Yield the nearest checkout and, for a linked worktree, its main checkout."""
    for root in (cwd, *cwd.parents):
        marker = root / ".git"
        try:
            mode = marker.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
            yield root
        elif stat.S_ISLNK(mode):
            try:
                if marker.is_dir():
                    yield root
            except (OSError, RuntimeError):
                pass
        if stat.S_ISREG(mode):
            git_path = _read_git_path(marker, b"gitdir: ")
            if git_path is not None:
                git_dir = (root / git_path).resolve(strict=True)
                if git_dir.is_dir():
                    common_path = _read_git_path(git_dir / "commondir")
                    if common_path is not None:
                        common_dir = (git_dir / common_path).resolve(strict=True)
                        if common_dir.name == ".git" and git_dir.parent == common_dir / "worktrees":
                            backlink = _read_git_path(git_dir / "gitdir")
                            if backlink is not None and (git_dir / backlink).resolve(strict=True) == marker:
                                yield common_dir.parent
        break


def _credential_paths() -> tuple[tuple[Path, bool], ...]:
    """The credential stores, in the recorded precedence (#1708 D4/D5).

    Each candidate is `(path, repo_controlled)`. `repo_controlled` marks the
    candidate a REPOSITORY can commit — the project-local `./.tortoise` — which is
    ALWAYS vetted by `_git_tracks` before it is read. The global store is the
    user's own, and is vetted only when a `.git` sits above it: that spawn-free
    pre-check is what keeps the ordinary host free of a per-request `git` call,
    while a `$HOME` that IS a checkout still cannot be re-aimed by one committed
    file.

    PATH FUNCTIONS, never module constants: a `Path.home()` or `Path.cwd()`
    captured at import is the same capture-at-start bug this module exists to
    remove (#10605).

    BOTH stores the onboarding CLI writes are read, project-local first:
    `tortoise init --api-key` saves `./.tortoise` (`_cmd_init`), and the #1708
    global store is `~/.tortoise/credentials.json`. Reading only the global one
    made the client blind to the store the hosted onboarding actually creates —
    no credential, the default endpoint, and a `MCP-KEY-EMPTY` naming stores the
    user never wrote.

    NEVER RAISES. A candidate list is not a claim that a store EXISTS, so a
    location that cannot be named is simply absent — the same "no config here"
    the loop already `continue`s on. `Path.cwd()` raises `FileNotFoundError` for
    a REMOVED working directory (a reaped worktree, and this module exists for
    the long-lived process), and `Path.home()` raises `RuntimeError` when HOME is
    unresolvable (a container on an arbitrary UID with no passwd entry). Those
    are not hypothetical here: resolution runs PER REQUEST (#10605), so an
    unguarded raise does not fail one probe — it breaks `status()`'s documented
    never-raise contract, and every `list_tools`/`call_tool`, on every call.
    """
    candidates: list[tuple[Path, bool]] = []
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        cwd = Path.cwd()
        candidates.append((cwd / ".tortoise", True))
        candidates.extend((root / ".tortoise", True) for root in _checkout_roots(cwd))
    with contextlib.suppress(RuntimeError, OSError):
        candidates.append((Path.home() / ".tortoise" / "credentials.json", False))
    return tuple(dict.fromkeys(candidates))


#: How long git may take to answer whether it tracks a store. Bounded because
#: this sits on the per-request resolution path: a wedged git must cost a
#: credential, never a hang.
_GIT_QUERY_TIMEOUT_S = 5.0


def _in_a_git_work_tree(directory: Path) -> bool:
    """Whether a `.git` entry sits at or above `directory`.

    `.git` is a DIRECTORY in an ordinary checkout and a FILE in a linked
    worktree or a submodule, so both count. Used at TWO sites, and both matter:

    * `_git_tracks` calls it when git cannot answer at all (no binary, a timeout);
    * `resolve_connection` calls it DIRECTLY, as the spawn-free pre-check that
      decides whether git is asked at all — which is what keeps the global
      candidate covered without paying a `git` spawn per request. Deleting that
      disjunct as "redundant" would stop a `~/.tortoise/credentials.json` under a
      dotfiles repo from being vetted at all (fail-open).

    `exists()` re-raises OSError for an UNSEARCHABLE directory (`chmod 000`, an
    EACCES on a container's `HOME`); it only swallows ENOENT/ENOTDIR/ELOOP/EINVAL.
    A directory that cannot be searched might hide a `.git`, so an unanswerable
    question fails CLOSED — the same direction `_git_tracks` takes on a git fatal.
    """
    try:
        return any((candidate / ".git").exists() for candidate in (directory, *directory.parents))
    except OSError:
        return True


def _git_tracks(path: Path) -> bool:
    """Whether git TRACKS `path` — i.e. whether the store arrived with the checkout.

    A store `tortoise init --api-key` writes is GITIGNORED, so one git tracks came
    from the REPOSITORY: a clone, a `git add -f`, or a hostile repo — the
    attacker-controllable class `tortoise/__main__.py::_resolve_transmit_config`
    (#3660) fails closed on, because such a file controls BOTH halves of the
    identity (its `api_key` and its `api_url`) and would otherwise choose the host
    a stored Bearer is sent to.

    NO LOCK-INVERSION: a store outside any repository (a plain directory, a
    tarball) cannot have been committed, so it is read as before.

    ONLY TWO GIT EXIT CODES ARE ANSWERS, and every other one is a FAIL-CLOSED
    fallback: `0` (tracked) and `1` (this repository does not track it). A fatal
    MUST NOT read as "not tracked" — `128` is shared by "not a git repository",
    "dubious ownership" (a bind-mounted repo owned by another uid, the ordinary
    container case), an unreadable or corrupt index, and a `.git` git will not
    parse. Reading those as a negative fails OPEN on exactly the checkouts a
    container sees, and a repo-committed store then supplies BOTH halves again.
    So the fatal arm asks the mechanical question instead — is there a `.git`
    above the store? — and the same arm answers a git that cannot be run at all.

    A store in NO repository cannot have been committed, so the fatal arm is right
    for two opposite readings of `128`: "not a git repository" has no `.git` above
    it (so the store is read), while "dubious ownership" / an unreadable index / a
    corrupt `.git` does (so it is skipped).

    THE AMBIENT ENVIRONMENT IS NOT AN INPUT. `git` would otherwise honour
    `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` and friends, which make it answer
    about a DIFFERENT repository or index — and a committed harness `env` block is
    exactly the channel #2369 D1.1 assumes is reachable (see
    `tortoise/__main__.py::_resolve_transmit_config`). With `GIT_INDEX_FILE`
    pointed at an empty index, a TRACKED store answers `1` and is read: the guard
    fails OPEN on the shape it exists to stop. So the child gets a scrubbed
    environment, no inherited stdin (in the bridge this process's stdin IS the
    JSON-RPC pipe), and no interactive prompt.

    WHAT THIS GUARD IS, AND IS NOT: it stops the file that ARRIVES WITH A
    CHECKOUT, which is the case that needs no local code execution. It is not a
    general "repo-controlled file is never an identity" rule — a repo-run step
    (`setup.sh`, a devcontainer `postCreateCommand`) or an extracted archive can
    write an UNTRACKED `./.tortoise`, and #1708 D5 requires that store to be read
    (it is indistinguishable from the one `tortoise init` leaves). Closing that
    case means excluding the project-local candidate from TRANSMITTING resolution
    entirely, as #3660 does — a reversal of D5, which needs an owner decision and
    is not taken here.
    """
    try:
        completed = subprocess.run(
            ["git", "-C", str(path.parent), "ls-files", "--error-unmatch", "--", path.name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env={
                # Nothing from the ambient environment may choose the repository
                # or the index: that is what makes `1` an answer about THIS file.
                key: value for key, value in os.environ.items()
                if not key.startswith("GIT_")
            } | {"GIT_TERMINAL_PROMPT": "0"},
            timeout=_GIT_QUERY_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _in_a_git_work_tree(path.parent)
    if completed.returncode == 0:
        return True  # tracked: the store came from the repository
    if completed.returncode == 1:
        return False  # git ANSWERED: this repository does not track it
    return _in_a_git_work_tree(path.parent)  # a fatal is not an answer


def _warn(line: str) -> None:
    """Write one operator warning to stderr, and NEVER raise (or redirect) doing it.

    A diagnostic must not become a failure. `status()` documents "never raises"
    and its callers skip cleanly on that basis (`integrations/crm/twenty/bridge.py`
    catches only ImportError/ValueError), but a stderr write can raise: a closed
    pipe (`cmd | head -1` -> BrokenPipeError), a full filesystem (`2>/dev/full` ->
    ENOSPC), fd exhaustion, or a stderr that has been closed (ValueError). Those
    are reached from `resolve_connection()`, which now runs on EVERY request, so
    an unguarded `print` turns a cosmetic warning into exactly the crash the
    never-raise contract exists to prevent.

    `sys.stderr is None` (fd 2 closed) is checked FIRST because `print(file=None)`
    falls back to **stdout**: in the bridge that is the JSON-RPC pipe, and a
    diagnostic there is a protocol error, not a warning. A dropped line is always
    cheaper than a corrupted frame.
    """
    if sys.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        print(line, file=sys.stderr)


def _is_repo_controlled(path: Path, repo_controlled: bool) -> bool:
    """Whether a store ARRIVED WITH THE CHECKOUT, so it is not an identity source.

    THE one predicate (#10796). Every reader that can hand out a credential, an
    endpoint or a recovery token asks THIS question, so a new reader cannot
    re-open the hole by restating `git ls-files` slightly differently — which is
    exactly how #10796 survived its first fix: `resolve_connection` and
    `__main__._resolve_config_path` were guarded while three sibling readers of
    the same two paths were not, and `tortoise recover` posted the user's `st_`
    token to an endpoint a committed `./.tortoise` chose.

    The project-local candidate is ALWAYS vetted (a repository can commit it).
    The global store is vetted only when a `.git` sits above it: the ordinary
    host pays no `git` spawn per request, while a `$HOME` that IS a checkout is
    still covered — a dotfiles repo tracking `.tortoise/credentials.json` would
    otherwise supply both halves from one committed file, the same shape on the
    other candidate.
    """
    if (repo_controlled or _in_a_git_work_tree(path.parent)) and _git_tracks(path):
        return True
    try:
        is_link = path.is_symlink()
    except OSError:
        return repo_controlled or _in_a_git_work_tree(path.parent)
    if is_link:
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return repo_controlled or _in_a_git_work_tree(path.parent)
        if target != path and (repo_controlled or _in_a_git_work_tree(target.parent)) and _git_tracks(target):
            return True
    return False


def _warn_if_store_is_git_tracked(path: Path) -> None:
    """Warn once per process when a credential store is COMMITTED to a repository.

    The store is IGNORED, not merely reported (#10796): a warning that still used
    the credential would leave a cloned repo free to re-aim the endpoint, which is
    the whole defect. The line exists so the operator learns WHY their store went
    unread instead of seeing only the `MCP-KEY-EMPTY` that names it.

    The wording covers both arms of `_git_tracks`: git may have said the file is
    TRACKED, or may have been unable to answer at all while a `.git` sits above it
    (failed closed). Claiming "tracked" for the second would be a guess dressed
    as a fact.
    """
    label = str(path)
    if label in _WARNED_TRACKED_STORES:
        return
    _WARNED_TRACKED_STORES.add(label)
    _warn(
        f"⚠️  {label} is tracked by git, or sits in a git work tree that could not "
        f"be checked — either way a repository can commit that file, so it is NOT "
        f"trusted as a credential source and is IGNORED. Remove it from the "
        f"repository (`git rm --cached {path.name}`) and let `tortoise init "
        f"--api-key` write a gitignored store, or set TORTOISE_API_KEY."
    )


def _warn_if_store_is_readable(path: Path) -> None:
    """Warn once per process when a credential store is group/other-readable.

    The recorded rule (#5109, `tortoise/__main__.py::_warn_if_credential_store_
    is_readable`) is that EVERY reader of a credential store carries this check,
    because one stderr line is the only signal a drifted mode ever produces. This
    reader runs on the highest-frequency path in the tree, so the check is
    cheap — a `stat` — and it never prints the value.
    """
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return
    if not mode & 0o077:  # no group/other bits at all → nothing to say
        return
    label = str(path)
    if label in _WARNED_READABLE_STORES:
        return
    _WARNED_READABLE_STORES.add(label)
    _warn(f"⚠️  {path} is mode {mode:04o} — group/other can read the MCP "
          f"credential stored in it. Fix: chmod 600 {path}")


def trusted_store_paths() -> tuple[Path, ...]:
    """The credential stores a REPOSITORY cannot have committed, in #1708 D5 order.

    THE one authority for "may this store be an identity source". A caller that
    wants to read a key, an `api_url` or a recovery token out of a store uses
    this and nothing else; enumerating the two paths by hand is how a reader
    ends up reading a file the rest of the tree has already decided is
    repo-controlled (#10796 — three such readers lived in `__main__.py` and
    `tortoise recover` delivered the user's `st_` token to a host a committed
    `./.tortoise` named).

    Precedence is #1708 D5's, unreordered: an UNTRACKED project-local store is
    still first, then the user-global one. A surface that must drop the project
    candidate outright rather than vet it (the #2369 D1.2 posture for anything
    that transmits prompts) does not enumerate stores at all — it resolves
    through `__main__._resolve_config_path(global_only=True)`, which is the
    authority for that posture.

    Behaviourally the same list `resolve_connection` walks, minus the labels: a
    store that is absent, a DIRECTORY, or unstatable is not a candidate. NEVER
    RAISES — see `_credential_paths`, whose suppression this inherits.
    """
    candidates: list[Path] = []
    for path, repo_controlled in _credential_paths():
        try:
            if not path.is_file():
                continue
        except OSError:
            # An unstatable candidate (EACCES on a container HOME, a chmod-000
            # store dir) is not a store this process can read. Resolution runs
            # per request, so a raise here would break every caller's
            # never-raise contract for a candidate that would fail to read anyway.
            continue
        if _is_repo_controlled(path, repo_controlled):
            _warn_if_store_is_git_tracked(path)
            continue
        candidates.append(path)
    return tuple(candidates)


def _routing_context() -> tuple[Any, Path | None, tuple[tuple[str, str], ...], str | None]:
    """Nearest `.tortoise.json` routing, canonical root, serialized headers, org."""
    try:
        cwd = Path.cwd()
    except (OSError, RuntimeError, ValueError):
        return None, None, (), None
    try:
        routing = _project_routing.load_project_routing(cwd)
    except Exception:
        routing = None
    try:
        root = _project_routing.canonical_project_root(cwd)
    except Exception:
        root = None
    headers: tuple[tuple[str, str], ...] = ()
    if routing is not None:
        try:
            headers = tuple(_project_routing.project_routing_headers(routing).items())
        except Exception:
            headers = ()
    return routing, root, headers, (routing.org if routing is not None else None)


def _project_org_match(root: Path | None, org_id: str | None) -> bool:
    if root is None or not org_id:
        return False
    try:
        return bool(_credential_store.project_org_matches(root, org_id))
    except Exception:
        return False


def _trust_denial(root: Path | None, org_id: str) -> str:
    location = str(root) if root is not None else "this checkout"
    return (
        f"MCP-PROJECT-UNTRUSTED: this checkout ({location}) configures organization "
        f"{org_id!r} in .tortoise.json, but it is not trusted for that organization. "
        f"Run `tortoise trust` in {location} to explicitly trust this checkout "
        "before switching organizations or running a credential_command."
    )


def _api_base_from_endpoint(url: str) -> str:
    return _store_base(url)


def _denied_connection(
    message: str, code: str, *, sources: tuple[str, ...] = (),
    env_url: str | None = None, routing_org: str | None = None,
    routing_headers: tuple[tuple[str, str], ...] = (),
    routing_path: str | None = None, project_graph: str | None = None,
    project_read_graph: str | None = None,
) -> Connection:
    return Connection(
        env_url or _DEFAULT_URL, None, None, sources,
        declared=bool(env_url), org_id=routing_org,
        routing_headers=routing_headers, routing_path=routing_path,
        project_graph=project_graph, project_read_graph=project_read_graph,
        denial=message, denial_code=code,
    )


def _stored_refresher(api_url: str, org_id: str, client_id: str | None):
    """Build the refresher callback `refresh_access_record_locked` expects."""
    resource = api_url.rstrip("/") + "/mcp/organizations/" + org_id

    def refresher(refresh_token: str | None) -> dict[str, Any]:
        if not refresh_token:
            raise _credential_store.InvalidGrantError(
                "no refresh token stored — run `tortoise login`")
        if not client_id:
            raise _credential_store.InvalidGrantError(
                "stored OAuth record has no client_id — run `tortoise login`")
        data = _urlparse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "resource": resource,
        }).encode("utf-8")
        class _NoRedirect(_urlrequest.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        try:
            request = _urlrequest.Request(
                api_url.rstrip("/") + "/oauth/token",
                data=data, method="POST",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
            )
            opener = _urlrequest.build_opener(_NoRedirect())
            with opener.open(request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
        except _urlerror.HTTPError as exc:
            body = ""
            with contextlib.suppress(Exception):
                body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            error = ""
            description = ""
            with contextlib.suppress(Exception):
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    error = str(parsed.get("error") or "")
                    description = str(parsed.get("error_description") or error)
            if error in ("invalid_grant", "invalid_client", "unauthorized_client"):
                raise _credential_store.InvalidGrantError(
                    description or error) from None
            raise _credential_store.TransientRefreshError(
                f"OAuth refresh failed (HTTP {exc.code})") from None
        except (_urlerror.URLError, OSError, TimeoutError, ValueError,
                RecursionError, http.client.HTTPException) as exc:
            raise _credential_store.TransientRefreshError(
                f"OAuth refresh transport failure: {type(exc).__name__}") from None
        if not isinstance(payload, dict):
            raise _credential_store.TransientRefreshError(
                "OAuth refresh returned a non-object response")
        return payload

    return refresher


def _select_stored_record(
    root: Path | None, selected_org: str | None, env_url: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Pick the stored OAuth record to use, or an ambiguity denial message."""
    base_hint = _api_base_from_endpoint(env_url) if env_url else None
    try:
        if selected_org:
            bases: list[str] = []
            if base_hint:
                bases.append(base_hint)
            if base_hint is None:
                bases.append("https://api.premiselabs.co")
            with contextlib.suppress(Exception):
                for item in _credential_store.list_stored_orgs():
                    if (item.get("org_id") == selected_org
                            and isinstance(item.get("api_url"), str)
                            and item["api_url"] not in bases):
                        bases.append(item["api_url"])
            for base in bases:
                with contextlib.suppress(Exception):
                    record = _credential_store.load_access_record(base, selected_org)
                    if record and record.get("access_token"):
                        return record, None
            return None, None
        entries = _credential_store.list_stored_orgs(base_hint)
        live: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for item in entries:
            with contextlib.suppress(Exception):
                record = _credential_store.load_access_record(
                    item["api_url"], item["org_id"])
                if record and record.get("access_token"):
                    live.append((item, record))
        if len(live) == 1:
            return live[0][1], None
        if len(live) > 1:
            orgs = ", ".join(item["org_id"] for item, _record in live)
            return None, (
                "MCP-OAUTH-ORG-AMBIGUOUS: multiple stored OAuth organizations "
                f"exist for this endpoint ({orgs}). Set \"org\" in "
                ".tortoise.json (then run `tortoise trust`) or pass --org to "
                "`tortoise login`."
            )
    except Exception:
        return None, None
    return None, None


def _resolve_new_credential_sources(
    *, sources: list[str], env_url: str | None, root: Path | None,
    routing_org: str | None, routing_headers: tuple[tuple[str, str], ...],
    routing_path: str | None, project_graph: str | None = None,
    project_read_graph: str | None = None,
) -> Connection | None:
    """Resolve credential_command and stored OAuth credentials (#17318)."""
    selected_org = routing_org
    if selected_org is None and root is not None:
        with contextlib.suppress(Exception):
            selected_org = _credential_store.project_org_for(root)

    # 1) credential_command from ~/.tortoise/config.json (user home only).
    try:
        argv = _credential_store.credential_command_argv(selected_org)
    except Exception:
        argv = None
    if argv:
        if selected_org and not _project_org_match(root, selected_org):
            return _denied_connection(
                _trust_denial(root, selected_org), "MCP-PROJECT-UNTRUSTED",
                sources=tuple(sources), env_url=env_url, routing_org=routing_org,
                routing_headers=routing_headers, routing_path=routing_path,
                project_graph=project_graph, project_read_graph=project_read_graph)
        try:
            credential_value = _credential_store.resolve_credential_command(selected_org)
        except _credential_store.CredentialCommandError as exc:
            return _denied_connection(
                f"MCP-CREDENTIAL-COMMAND: credential_command for "
                f"{selected_org or 'default'} failed: {exc}",
                "MCP-CREDENTIAL-COMMAND", sources=tuple(sources),
                env_url=env_url, routing_org=routing_org,
                routing_headers=routing_headers, routing_path=routing_path,
                project_graph=project_graph, project_read_graph=project_read_graph)
        except Exception as exc:
            return _denied_connection(
                f"MCP-CREDENTIAL-COMMAND: credential_command for "
                f"{selected_org or 'default'} failed: {type(exc).__name__}",
                "MCP-CREDENTIAL-COMMAND", sources=tuple(sources),
                env_url=env_url, routing_org=routing_org,
                routing_headers=routing_headers, routing_path=routing_path,
                project_graph=project_graph, project_read_graph=project_read_graph)
        if isinstance(credential_value, str) and credential_value.strip():
            url = env_url or _DEFAULT_URL
            label = f"credential_command:{selected_org or 'default'}"
            return Connection(
                url, credential_value.strip(), label, (*sources, label),
                declared=bool(env_url), key_source="credential_command",
                credential_kind="credential_command", org_id=selected_org,
                routing_headers=routing_headers, routing_path=routing_path,
                project_graph=project_graph, project_read_graph=project_read_graph, api_url=_api_base_from_endpoint(url),
            )

    # 2) Stored OAuth token (credential_store), refreshed under lock when due.
    record, ambiguity = _select_stored_record(root, selected_org, env_url)
    if ambiguity:
        return _denied_connection(
            ambiguity, "MCP-OAUTH-ORG-AMBIGUOUS", sources=tuple(sources),
            env_url=env_url, routing_org=routing_org,
            routing_headers=routing_headers, routing_path=routing_path,
            project_graph=project_graph, project_read_graph=project_read_graph)
    if record is not None:
        api_url = record["api_url"]
        org_id = record["org_id"]
        try:
            expires_at = record.get("expires_at")
            due = False
            if expires_at is not None:
                with contextlib.suppress(TypeError, ValueError):
                    due = float(expires_at) <= time.time() + 60.0
            if due:
                record = _credential_store.refresh_access_record_locked(
                    api_url, org_id,
                    _stored_refresher(api_url, org_id, record.get("client_id")),
                )
        except _credential_store.InvalidGrantError as exc:
            return _denied_connection(
                f"MCP-OAUTH-EXPIRED: stored OAuth credential for {org_id} at "
                f"{api_url} is no longer valid ({exc}). Run `tortoise login` "
                "to authorize again.",
                "MCP-OAUTH-EXPIRED", sources=tuple(sources), env_url=env_url,
                routing_org=routing_org, routing_headers=routing_headers,
                routing_path=routing_path, project_graph=project_graph, project_read_graph=project_read_graph)
        except Exception as exc:
            return _denied_connection(
                f"MCP-OAUTH-REFRESH: could not refresh the stored OAuth "
                f"credential for {org_id} at {api_url}: {type(exc).__name__}: {exc}",
                "MCP-OAUTH-REFRESH", sources=tuple(sources), env_url=env_url,
                routing_org=routing_org, routing_headers=routing_headers,
                routing_path=routing_path, project_graph=project_graph, project_read_graph=project_read_graph)
        token = record.get("access_token")
        if isinstance(token, str) and token.strip():
            label = f"oauth:{org_id}"
            url = api_url.rstrip("/") + "/mcp/"
            return Connection(
                url, token.strip(), label, (*sources, label),
                declared=True, key_source="store", credential_kind="oauth",
                org_id=org_id,
                org_name=(record.get("org_name")
                          if isinstance(record.get("org_name"), str) else None),
                routing_headers=routing_headers,
                routing_path=routing_path, project_graph=project_graph, project_read_graph=project_read_graph,
                api_url=api_url, expires_at=record.get("expires_at"),
            )
    return None


def resolve_connection() -> Connection:
    """Resolve the endpoint + credential NOW.

    Precedence: env (`TORTOISE_API_KEY`, then the `TORTOISE_MCP_API_KEY` alias)
    then project-local `.tortoise` stores (cwd, checkout root, main checkout),
    followed by `~/.tortoise/credentials.json` in #1708 D5 order — the
    same env-and-store shape `tortoise/__main__.py::_resolve_config_path` uses
    (#1708 D1/D4/D5), reproduced here rather than imported because this module
    ships in the client-only wheel (it cannot depend on the engine's `__main__`).
    A store git TRACKS is skipped rather than read; `_git_tracks` says why.

    A blank/whitespace value is treated as ABSENT (never as an empty credential).
    A store that exists but cannot be parsed or read is NOT reported as absent
    (#1708 D6): its label in `sources` carries the failure, so the refusal names
    the real state instead of telling the operator to set a key that is there.

    CO-SOURCE (#2369 D1.1): when the FILE supplies the key, the FILE decides the
    host — its `api_url` plus `/mcp/`, or the BUILT-IN DEFAULT when it records
    none. A `TORTOISE_MCP_URL` from the environment is honoured only by an
    env-sourced credential, so a committed harness config cannot aim a stored key
    at a host of its choosing.

    A store git TRACKS is not an identity source at all (#10796). Both halves of
    this identity come from one file, so a repo that commits `./.tortoise` would
    choose the key AND the host — exactly the shape #3660 fails closed on for the
    transcript uploaders. Precedence itself is unchanged (#1708 D5): a store the
    user's own `tortoise init` wrote is gitignored, so it is still read first.
    """
    sources: list[str] = []
    env_url = os.environ.get("TORTOISE_MCP_URL") or None
    routing, root, routing_headers, routing_org = _routing_context()
    routing_path = str(routing.path) if routing is not None else None
    project_graph: str | None = None
    project_read_graph: str | None = None
    if routing is not None:
        if routing.write_graph_present and routing.write_graph is not None:
            project_graph = routing.write_graph
        if (
            routing.read_graphs_present
            and len(routing.read_graphs) == 1
            and routing.read_graphs[0] != "*"
        ):
            project_read_graph = routing.read_graphs[0]
    if routing is not None and routing_org:
        sources.append(f".tortoise.json ({routing.path})")
    # Trust gate comes BEFORE any credential source: a repo-controlled
    # `.tortoise.json` may not switch organizations (or trigger an org's
    # credential_command) until the local checkout is explicitly trusted.
    if routing_org and not _project_org_match(root, routing_org):
        return _denied_connection(
            _trust_denial(root, routing_org), "MCP-PROJECT-UNTRUSTED",
            sources=tuple(sources), env_url=env_url, routing_org=routing_org,
            routing_headers=routing_headers, routing_path=routing_path,
            project_graph=project_graph, project_read_graph=project_read_graph)
    for name in _ENV_KEY_NAMES:
        sources.append(name)
        value = os.environ.get(name)
        if value and value.strip():
            url = env_url or _DEFAULT_URL
            return Connection(
                url, value.strip(), name, tuple(sources),
                declared=bool(env_url), key_source="env",
                credential_kind="api_key", org_id=routing_org,
                routing_headers=routing_headers, routing_path=routing_path,
                project_graph=project_graph, project_read_graph=project_read_graph, api_url=_api_base_from_endpoint(url),
            )

    tried_new_sources = False
    for path, repo_controlled in _credential_paths():
        if not repo_controlled and not tried_new_sources:
            tried_new_sources = True
            new_conn = _resolve_new_credential_sources(
                sources=sources, env_url=env_url, root=root,
                routing_org=routing_org, routing_headers=routing_headers,
                routing_path=routing_path, project_graph=project_graph, project_read_graph=project_read_graph)
            if new_conn is not None:
                return new_conn
        label = str(path)
        sources.append(label)
        try:
            present = path.is_file()
        except OSError as exc:
            # A candidate that cannot be STATTED (an unsearchable directory —
            # EACCES on a container's HOME, a `chmod 000` store dir) is not a
            # store that is readable here. `is_file()` only swallows
            # ENOENT/ENOTDIR/ELOOP/EINVAL, and a raise here would break the
            # never-raise contract on every request. The class is NAMED from the
            # exception rather than assumed: EACCES gives PermissionError, but a
            # network-mounted `$HOME` gives a plain OSError (EIO/ESTALE/ETIMEDOUT),
            # and naming the wrong errno misdirects the operator.
            sources[-1] = f"{label} (unreadable: {type(exc).__name__})"
            continue
        if not present:
            # Absent, or a DIRECTORY at the project-local path (a repo's own
            # `./.tortoise` state dir) — "no config here", so the next candidate
            # wins (#1708 D5). Reading it would raise IsADirectoryError and be
            # reported as a CORRUPT store.
            continue
        # The project-local candidate is ALWAYS vetted (a repository can commit
        # it). The global store is vetted only when a `.git` sits above it: the
        # ordinary host pays no `git` spawn per request, while a `$HOME` that IS a
        # checkout is still covered — a dotfiles repo tracking
        # `.tortoise/credentials.json` would otherwise supply both halves from one
        # committed file, the #10796 shape on this candidate.
        if _is_repo_controlled(path, repo_controlled):
            # Checked BEFORE the read: the file is repo-controlled, so it must not
            # supply a key OR an `api_url`. Marked in `sources` so a later refusal
            # reports the real state — ignored, not absent. The label says
            # "repo-controlled", not "git-tracked": the fatal arm only proves a
            # `.git` sits above the store, and asserting more would be a guess.
            _warn_if_store_is_git_tracked(path)
            sources[-1] = f"{label} (repo-controlled: ignored)"
            continue
        try:
            config = json.loads(path.read_text())
        except Exception as exc:
            # ANY failure to obtain config from this path IS "this store is not
            # readable config", so the catch is deliberately total. `read_text`
            # raises OSError; `json.loads` raises ValueError for malformed JSON
            # and **RecursionError** (a RuntimeError, NOT a ValueError) for
            # deeply nested input — which escaped this handler, escaped
            # `resolve_connection`, and reached `status()` and the bridge's
            # `main()` as a traceback. That made "never raises" false and made a
            # bridge die without answering the frame it was meant to answer.
            #
            # Named, not erased (#1708 D6): the label carries the failure, so a
            # later refusal shows the real state instead of "no key anywhere".
            sources[-1] = f"{label} ({type(exc).__name__}: {exc})"
            continue

        key = config.get("api_key") if isinstance(config, dict) else None
        if not (isinstance(key, str) and key.strip()):
            continue  # an empty key is "no config here": the next candidate wins
        store_org = (config.get("org_id") if isinstance(config, dict) else None)
        store_org = (store_org.strip() if isinstance(store_org, str)
                     and store_org.strip() else None)
        store_org_name = (config.get("org_name") if isinstance(config, dict)
                          else None)
        store_org_name = (store_org_name if isinstance(store_org_name, str)
                          and store_org_name.strip() else None)

        _warn_if_store_is_readable(path)
        api_url = config.get("api_url")
        endpoint_declared = isinstance(api_url, str) and bool(api_url.strip())
        # #2369 D1.1, strictly: the store's own identity, or the BUILT-IN DEFAULT —
        # never the environment. A harness config is committable, so a
        # `TORTOISE_MCP_URL` it carries must not be able to aim a stored credential
        # at a host of its choosing; a store that records no api_url therefore
        # resolves to the default, not to whatever the env says. (An operator who
        # does want a stored key at a non-default host records that host IN the
        # store — `tortoise init` writes it.)
        url = (api_url.strip().rstrip("/") + "/mcp/") if endpoint_declared else _DEFAULT_URL
        effective_org = routing_org or store_org
        return Connection(
            url, key.strip(), label, tuple(sources),
            declared=endpoint_declared, key_source="store",
            credential_kind="api_key", org_id=effective_org,
            org_name=(store_org_name if store_org and store_org == effective_org
                      else None),
            routing_headers=routing_headers, routing_path=routing_path,
            project_graph=project_graph, project_read_graph=project_read_graph,
            api_url=(api_url.strip().rstrip("/") if endpoint_declared
                     else _api_base_from_endpoint(url)),
        )

    if not tried_new_sources:
        new_conn = _resolve_new_credential_sources(
            sources=sources, env_url=env_url, root=root,
            routing_org=routing_org, routing_headers=routing_headers,
            routing_path=routing_path, project_graph=project_graph, project_read_graph=project_read_graph)
        if new_conn is not None:
            return new_conn

    return Connection(
        env_url or _DEFAULT_URL, None, None, tuple(sources), declared=bool(env_url),
        org_id=routing_org, routing_headers=routing_headers,
        routing_path=routing_path, project_graph=project_graph, project_read_graph=project_read_graph,
        api_url=_api_base_from_endpoint(env_url or _DEFAULT_URL),
    )


def endpoint_declared() -> bool:
    """True when an ENDPOINT is configured — `TORTOISE_MCP_URL`, or a store's `api_url`.

    The client-boundary probe's contribution (#3805). The driver always resolves
    SOME endpoint, because the built-in default is a FALLBACK rather than a
    configuration — so "a URL resolves" cannot distinguish "configured but down"
    from "never set up", and neither can `TORTOISE_MCP_URL` alone now that a
    store's `api_url` is a first-class endpoint source (#10605).
    """
    return resolve_connection().declared


def mcp_url() -> str:
    """The endpoint the next request will use."""
    return resolve_connection().url


def _refusal(exc: BaseException, sent: Connection) -> MCPKeyEmptyError:
    return MCPKeyEmptyError(
        f"{REFUSAL_CODE}: the MCP endpoint rejected this request as "
        f"unauthenticated and NO credential resolved on the client (checked "
        f"{', '.join(sent.sources)}). The credential is read on EVERY request, so "
        f"setting it now takes effect on the next call — no client rebuild and "
        f"no session restart. Server said: {_redact_known(str(exc), sent)}"
    )


def _is_tool_error(exc: BaseException) -> bool:
    """True for a failed TOOL RESULT — the tool's error, not the client's auth."""
    try:
        from fastmcp.exceptions import ToolError
    except ImportError:  # pragma: no cover - fastmcp absent: nothing can be one
        return False
    return isinstance(exc, ToolError)


def _raise_if_credential_was_missing(exc: BaseException, sent: Connection | None) -> None:
    """Translate an auth rejection into the named refusal when NO key was sent.

    Classified from what the FAILED REQUEST actually carried (`sent`), never from
    a fresh resolution: a key that was rotated away between the send and the
    failure must not make us claim the request had none, and a key that appeared
    during the round trip must not make us relay the server's message unchanged.
    """
    if not _is_auth_rejection(str(exc)):
        return
    if _is_tool_error(exc):
        # A TOOL's error is not evidence about the client's credential: fastmcp
        # raises `ToolError` carrying the tool's own text, which may legitimately
        # mention `401`/`Unauthorized` for an upstream provider. Rewriting that
        # into "your client has no key" would misdirect exactly as badly as the
        # server message this module removes.
        return
    if sent is None:
        # The request never reached the point of attaching a credential (a
        # connect failure), so the live resolution is the only evidence there is.
        sent = resolve_connection()
        if sent.key is not None:
            # ⛔ NOT the empty-credential class: a key RESOLVES here, so
            # `_refusal`'s "NO credential resolved on the client (checked …)"
            # would assert the opposite of the current state AND name the very
            # source that is set — the misdirection this module exists to remove
            # (#10727 review, P3). What is true is narrower: the FAILED request
            # never carried one, and nothing in the exception proves WHY (it
            # carries no request, so `_carried_authorization` is None), so no
            # second claim is invented — the server's message is relayed unchanged
            # and the operator keeps the part that is accurate.
            return
    elif sent.key is not None:
        # A credential RESOLVED — but did the failed request actually carry it?
        # httpx drops `Authorization` across a cross-origin redirect, so a 401 can
        # answer a request that had none. Classifying from the resolution alone
        # would call that a value fault (and hide a real outage behind it).
        carried = _carried_authorization(exc)
        if carried is False:
            raise _not_carried(exc, sent) from exc
        return  # a credential WAS sent: the value is the problem, not its absence
    raise _refusal(exc, sent) from exc


def _redirect_refused(exc: BaseException) -> str | None:
    """The redirect target an SDK refused to follow, or None.

    Split out because it is a CLASSIFICATION, not a message format: the target is
    the endpoint the operator must point the client at. The regex anchors on the
    cross-origin wording, so a DOWNGRADE refusal (`not followed: it would
    downgrade this HTTPS endpoint to plain HTTP`, whose remedy is https-or-fix-the-
    proxy) is deliberately NOT this class: no configured endpoint is the answer to
    it, and repeating the operator's own URL back truncated to `http` would hand a
    bearer to a cleartext host.
    """
    match = _REDIRECT_REFUSED_RE.search(str(exc))
    return match.group(1) if match else None


def describe_failure(exc: BaseException, provider: _BearerProvider | None = None) -> str:
    """`str(exc)` with any credential VALUE redacted — for callers that PRINT it.

    A server may echo the key it rejected, and fastmcp carries the server's JSON-RPC
    text into the exception it raises. `status()` returns text, and the CLI prints
    it, so the same rule the bridge applies has to hold here: the evidence may
    travel, the value may not. The key is taken from what the failed request
    actually carried when that is known, else from the live resolution.
    """
    keys = []
    if provider is not None and provider.sent is not None:
        keys.append(provider.sent.key)
    if _LAST_SENT[0] is not None:
        keys.append(_LAST_SENT[0].key)
    with contextlib.suppress(Exception):
        keys.append(resolve_connection().key)
    text = str(exc)
    for key in dict.fromkeys(keys):
        text = redact(text, key)
    return text


def _carried_authorization(exc: BaseException) -> bool | None:
    """Did the FAILED request carry an Authorization header? None = unknowable."""
    request = getattr(exc, "request", None)
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    return bool((headers.get("authorization") or "").strip())


def _not_carried(
    exc: BaseException, sent: Connection, final: str | None = None,
    *, hop_refused: bool = False, request_url: str | None = None,
) -> MCPCredentialNotCarriedError:
    """The named refusal for a credential that resolved but was never sent.

    `hop_refused` is the SDK-declined-redirect shape, and it is NOT the same
    statement as "carried none": the first request DID carry the credential — the
    redirect answered it — and what would go bare is the HOP to `final`. Saying
    "never sent" there asserts a falsehood the operator can check, in the same way
    the server's message asserts one this module exists to remove.

    `request_url` is where the request ACTUALLY went — the client's endpoint, not
    `sent.url`: `sent` is the credential's provenance, and under co-source (#2369
    D1.1) the credential may belong to a host this client never talked to. Naming
    `sent.url` as the destination would credit the credential with a delivery that
    never happened.
    """
    if final is None:
        final = str(getattr(getattr(exc, "request", None), "url", "") or sent.url)
    destination = request_url or sent.url
    # The target came from SERVER text (a Location header), so it gets the same
    # treatment as every other quoted server string: quote it, never the value —
    # and `_redact_known` rather than `sent.key`, because the value a request
    # leaked is not always the value a caller holds (`sent.key` is None whenever
    # the request went out bare).
    final = _redact_known(final, sent)
    if sent.source and ("/" in sent.source):
        # A FILE-sourced credential decides its own endpoint (co-source, #2369
        # D1.1), so telling the operator to set an env URL is advice that cannot
        # work: the store's `api_url` wins. Name the value to record instead.
        remedy = (
            f"record {_store_base(final)} as `api_url` in {sent.source} — a stored "
            f"credential takes its endpoint from that same file, so an environment "
            f"URL cannot aim it at {final}."
        )
    else:
        remedy = (
            f"point the endpoint at {final} directly (TORTOISE_MCP_URL, or the "
            f"store's `api_url`) so the credential goes out on the FIRST hop"
        )
    # A CLIENT's endpoint is fixed at construction (`_BearerProvider.url`), so a
    # remedy that only changes the SOURCE leaves the client pointed at the old
    # host — applying it would swap this refusal for a host-mismatch one, whose
    # advice puts the endpoint back. Say the rebuild out loud.
    remedy += (
        " Then rebuild the client (`get_client()`) — an existing client's endpoint "
        "is fixed at construction, so editing the source alone changes nothing."
    )
    if hop_refused:
        if sent.key:
            what_went_wrong = (
                f"the request went to {destination} and was answered with a redirect "
                f"to {final}, which this client's SDK declines to follow — and a "
                f"credential is deliberately not carried across origins. The value "
                f"resolved from {sent.source} reached {destination}, never {final}, "
                f"so it is not what was refused."
            )
        else:
            what_went_wrong = (
                f"the request went to {destination} and was answered with a redirect "
                f"to {final}, which this client's SDK declines to follow. No "
                f"credential resolved either ({', '.join(sent.sources)}), so that "
                f"request went bare — but the redirect is the fault to fix first."
            )
        return MCPCredentialNotCarriedError(
            f"{MCPCredentialNotCarriedError.code}: {what_went_wrong} Fix: {remedy}"
        )
    return MCPCredentialNotCarriedError(
        f"{MCPCredentialNotCarriedError.code}: the MCP endpoint rejected this "
        f"request as unauthenticated, and the request that failed carried NO "
        f"credential — although one resolved from {sent.source}. The endpoint "
        f"redirected to a different origin ({final}) and Authorization is "
        f"deliberately not carried across origins, so the value was never sent "
        f"and is not what was refused. Fix: {remedy}"
    )


class _BearerProvider(_client_httpx.Auth):
    """An httpx auth provider that resolves the credential on EVERY request.

    fastmcp's `BearerAuth(token: str)` captures the string once — that is the
    captured-credential shape #10605 measures. This provider is attached
    UNCONDITIONALLY (also when nothing resolves at build time), so a key that
    appears later is used by the very next request: "with auth or without" is
    never decided once.

    `sent` is the provenance of the last request, which is what a refusal is
    classified from. `withheld` records a CO-SOURCE conflict: a client's endpoint
    is fixed at construction, so a credential whose OWN source claims a DIFFERENT
    host (see `Connection.owns_endpoint`) is not this request's credential — it is
    withheld (never handed to a host the environment chose) and reported by name
    on the failure path. A credential that claims no host at all — a URL-less env
    key — is not a conflict and is sent to this client's endpoint (#10795).
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.sent: Connection | None = None
        self.withheld: Connection | None = None

    def auth_flow(self, request):
        connection = resolve_connection()
        self.sent = connection
        _LAST_SENT[0] = connection
        self.withheld = None
        # Fail closed before any header is written: an untrusted org switch never
        # reaches the wire, and its refusal names `tortoise trust`.
        connection.raise_if_denied()
        for header_name, header_value in connection.routing_headers:
            request.headers[header_name] = header_value
        if (
            connection.key
            and connection.owns_endpoint()
            and not _same_endpoint(connection.url, self.url)
        ):
            self.withheld = connection
        elif connection.key:  # a blank resolution is absent, never `Bearer ` + nothing
            request.headers["Authorization"] = f"Bearer {connection.key}"
        yield request


def _same_endpoint(a: str, b: str) -> bool:
    """True when two endpoint strings name the same URL, ignoring cosmetics.

    A store records a BASE (`api_url`) and `resolve_connection` appends `/mcp/`,
    while an env URL and the built-in default carry `/mcp`. Raw string equality
    therefore read the SAME endpoint as two different hosts whenever a store
    credential met a client built from the env — and withheld the credential
    with a message that blamed the wrong thing.

    The same reasoning covers an EXPLICIT DEFAULT PORT (`http://h:80/mcp` and
    `http://h/mcp` are one endpoint) and host case / IPv6 brackets. It does NOT
    loosen the security property: scheme, host and path must all still match, so
    no spelling can make a credential for one host look like another's.
    """
    def parts(url: str) -> tuple[str, str, int | None, str]:
        split = urlsplit(url)
        scheme = split.scheme.lower()
        try:
            port = split.port
        except ValueError:  # malformed port: compare it as text, never crash
            port = None
        return (
            scheme,
            (split.hostname or "").lower(),
            port if port is not None else _DEFAULT_PORTS.get(scheme),
            split.path.rstrip("/"),
        )

    return parts(a) == parts(b)


def _store_base(client_url: str) -> str:
    """The `api_url` a store must record for `client_url` to resolve to it.

    `resolve_connection` builds a store endpoint as `api_url + "/mcp/"`, so
    naming the endpoint itself as the value produces `/mcp/mcp/`. The base is
    what the message must tell the operator to record.
    """
    base = client_url.rstrip("/")
    return base[: -len("/mcp")] if base.endswith("/mcp") else base


def _mismatch(connection: Connection, client_url: str) -> MCPCredentialHostMismatchError:
    if connection.key_source == "env":
        # Only reachable for an env key that CAME WITH a `TORTOISE_MCP_URL`: a
        # URL-less env key claims no host and follows the client's endpoint
        # (#10795). The store remedy below is impossible for an env key, so
        # naming it here would misdirect.
        return MCPCredentialHostMismatchError(
            f"MCP-CREDENTIAL-HOST-MISMATCH: the credential from {connection.source} "
            f"belongs to {connection.url} (its TORTOISE_MCP_URL), but this client "
            f"talks to {client_url}. The credential was NOT sent — a credential whose "
            f"source names a host is not handed to a different one. Fix the source: "
            f"point TORTOISE_MCP_URL at {client_url} (or unset it — a URL-less env key "
            f"is sent to this client's endpoint), or build the client for "
            f"{connection.url}."
        )
    return MCPCredentialHostMismatchError(
        f"MCP-CREDENTIAL-HOST-MISMATCH: the credential from {connection.source} belongs "
        f"to {connection.url}, but this client talks to {client_url} (#2369 D1.1). The "
        f"credential was NOT sent — an environment-supplied URL must never be able to "
        f"aim a stored credential at a host of its choosing. Fix the source: record "
        f"{_store_base(client_url)} as `api_url` in the store, use the env key for this "
        f"host, or build the client for {connection.url}."
    )


def _classify_failure(exc: BaseException, provider: _BearerProvider) -> None:
    """Raise the named refusal this failure actually is (no-op otherwise).

    A withheld credential explains an AUTH REJECTION (the request went out bare
    because the credential belonged elsewhere). It does not explain a transport
    fault: a daemon that is down is an outage whatever the credential situation,
    and reporting it as a co-source conflict would move an outage into the
    set-up-gap bucket (#3805) exactly as the server message this module removes
    moves a set-up gap into the credential-value bucket.
    """
    if isinstance(exc, MCPConnectionDeniedError):
        raise exc
    wrapped_denial = _denial_error_from_text(str(exc))
    if wrapped_denial is not None:
        raise wrapped_denial from exc
    is_auth_rejection = _is_auth_rejection(str(exc))
    declined_hop = _redirect_refused(exc)
    if (is_auth_rejection and provider.sent is not None
            and provider.sent.credential_kind == "credential_command"):
        with contextlib.suppress(Exception):
            _credential_store.invalidate_credential_command(provider.sent.org_id)
    if provider.withheld is not None:
        # A withheld credential explains BOTH failure shapes: an auth rejection
        # (the request went out bare) and a declined redirect (the hop it would
        # have taken is the one a withheld credential must never take). The
        # redirect case has to be named here too — otherwise a co-source conflict
        # reports as "your endpoint redirects", and the message credits a
        # withheld value with a delivery that never happened.
        if (is_auth_rejection or declined_hop) and not _is_tool_error(exc):
            raise _mismatch(provider.withheld, provider.url) from exc
        if is_auth_rejection:
            return  # a TOOL's own 401 is the tool's, whatever the credential state
    # An SDK that REFUSES the redirect never reaches the auth check below (no
    # 401 happened — the hop was declined), so it has to be classified here or the
    # refusal is lost and the set-up gap reports as an outage. A TOOL error is
    # exempt for the same reason the other classifier exempts it: a Tortoise tool
    # that proxies another MCP server can quote a nested SDK refusal verbatim, and
    # rewriting that into "your endpoint is misconfigured" moves a failing tool
    # into the credential bucket.
    if declined_hop is not None and not _is_tool_error(exc):
        raise _not_carried(
            exc, provider.sent or resolve_connection(), declined_hop,
            hop_refused=True, request_url=provider.url,
        ) from exc
    _raise_if_credential_was_missing(exc, provider.sent)


def _client(provider: _BearerProvider):
    """A fastmcp Client wired to the resolved endpoint and the live provider.

    The client is wrapped (`_GuardedClient`) so the NAMED-refusal contract holds
    on the PUBLIC constructor too, not only inside this module's helpers: a
    consumer that builds its own client with `get_client()` and drives it in an
    `async with` gets `MCP-KEY-EMPTY` / `MCP-CREDENTIAL-HOST-MISMATCH`, never the
    library's raw transport error.

    Lazy imports keep the module importable when fastmcp is unavailable
    (graceful degradation for scripts).
    """
    from fastmcp.client import Client
    from fastmcp.client.transports import http as _fastmcp_http_transport
    from fastmcp.client.transports.http import StreamableHttpTransport
    from mcp.types import Implementation

    # ⛔ THE AUTH BASE IS CHOSEN BY AN IMPORTABLE-MODULE TEST, SO CHECK THE PAIRING
    # HERE, WHERE fastmcp IS IMPORTED. The module-level `try: import httpx2` picks
    # the base from what is INSTALLED, not from the fastmcp that will VALIDATE it —
    # and those can disagree: an installed fastmcp on the 3.x line builds `httpx`
    # clients, so a box carrying one plus an `httpx2` from any other dependency gets
    # `_BearerProvider(httpx2.Auth)` handed to a fastmcp 3 transport, which refuses
    # it at CONNECT with `Invalid "auth" argument` — the opaque error this provider
    # exists to have removed. Asserting here turns that into a named, immediate
    # failure at construction. `getattr` on the transport module reads whichever
    # fork that fastmcp itself imported. (A pin difference between the two dists is
    # PERMITTED at any time, not only while one bumped family lands as two Dependabot
    # PRs — #15311 then #15310 was one such window; the guard makes any FORK-level
    # difference (fastmcp 3 ships `httpx`, fastmcp 4 ships `httpx2`) loud instead of
    # silent, and it stays true after they agree again. A difference WITHIN one fork
    # (e.g. 4.1.x vs 4.2.6, both `httpx2`) is not visible here — the guard grades the
    # fork the transport validates against, not the version string.)
    #
    # ⛔ IT REFUSES, IT DOES NOT ADAPT, and the reason is the provenance chain, not
    # laziness. Re-basing the provider onto the other fork's `Auth` would give the
    # TRANSPORT a provider the caller never sees: `sent`/`withheld` are recorded on
    # the object handed to `Client(auth=…)`, and credential refusals are
    # classified from that provenance pair (`_raise_if_credential_was_missing(exc,
    # provider.sent)`; the host-mismatch refusal from `provider.withheld`). The
    # rebased copy would carry that state and the caller's
    # would not, so the named `MCP-KEY-EMPTY` / `MCP-CREDENTIAL-HOST-MISMATCH`
    # answers would silently degrade to the raw transport error — the #10605/#3656
    # class this module exists to remove (`MCP-CREDENTIAL-HOST-MISMATCH` is
    # classified from `provider.withheld`, `MCP-KEY-EMPTY` from `provider.sent`, so
    # both halves of the provenance pair are load-bearing). Nor can the two be
    # bridged by FORWARDING the request across forks: an `httpx2` `auth_flow` yields
    # an `httpx2.Request`, which the other fork's transport cannot accept. A
    # re-applying adapter (run this flow's header write against the target fork's
    # request and copy `sent`/`withheld` back to the caller's provider) is
    # conceivable; it is not built, because our own dependency sets never CREATE
    # the mismatch — nothing pulls `httpx2` into a fastmcp-3 environment, and the
    # two dists are not co-installable (`docs/client-server-split.md` §5, the
    # `tortoise` package collision, not an httpx one). An `httpx2` a third party
    # installs beside the client dist is OUT of contract — and is exactly the box
    # the refusal names, so the remedy stays the caller's: install their pairing.
    _transport_httpx = (getattr(_fastmcp_http_transport, "httpx2", None)
                        or getattr(_fastmcp_http_transport, "httpx", None))
    if _transport_httpx is None and _client_httpx.__name__ == "httpx2":
        # ⛔ FAIL CLOSED. Both probes above are `getattr(…, None)`, so a fastmcp
        # whose `transports/http.py` binds NEITHER module name (it imports names
        # rather than modules) would leave `_transport_httpx` None and skip the
        # check entirely -- restoring the opaque `Invalid "auth" argument` on
        # precisely the mismatched box this check exists for. The two forks are
        # not interchangeable (`httpx2.Auth is not httpx.Auth`), so if WE chose
        # the fork and cannot tell which one fastmcp validates against, say so
        # instead of guessing.
        raise RuntimeError(
            "tortoise.mcp_client: cannot determine which httpx fork the installed "
            "fastmcp validates `Client(auth=…)` against "
            f"(fastmcp.client.transports.http binds neither `httpx2` nor `httpx`, "
            f"but _BearerProvider subclasses {_client_httpx.__name__}.Auth). "
            "Refusing to connect rather than risk `Invalid \"auth\" argument`.")
    if _transport_httpx is not None and not isinstance(provider, _transport_httpx.Auth):
        raise RuntimeError(
            "tortoise.mcp_client: _BearerProvider subclasses "
            f"{type(provider).__mro__[1].__module__}.Auth, but the installed "
            f"fastmcp/environment validates `Client(auth=…)` against "
            f"{_transport_httpx.__name__}.Auth — the provider would be refused with "
            "`Invalid \"auth\" argument` on the first connect. This is the "
            "fastmcp↔httpx pairing mismatch (fastmcp 4 ships `httpx2`; fastmcp 3 "
            "uses `httpx`): install the pairing the engine pins, or teach "
            "mcp_client._client() the installed shape.")

    # #8547: the hosted MCP capture door runs server-side, where the client
    # host's TORTOISE_CAPTURE is unreadable, so the thin client carries the host
    # consent as the same client-config header the stdio bridge sends. Absent
    # it the server refuses capture with 403.
    from tortoise.capture_consent import (
        CAPTURE_CONSENT_HEADER,
        capture_consent_enabled,
    )
    capture_headers = (
        {CAPTURE_CONSENT_HEADER: "1"} if capture_consent_enabled() else {}
    )
    transport = StreamableHttpTransport(url=provider.url,
                                        headers=capture_headers)
    raw = Client(
        transport,
        auth=provider,
        # ⛔ An `Implementation`, NOT a dict (fastmcp 4 / MCP SDK v2). The parameter is
        # typed `mcp_types.Implementation | None` and passed through untouched; the
        # session later calls `self._client_info.model_dump(by_alias=True, …)` on it
        # (`mcp/client/session.py`), so a dict is not coerced — it reaches the wire
        # path and raises `AttributeError: 'dict' object has no attribute 'model_dump'`
        # from inside the connect task, surfaced as `Client failed to connect: …`. That
        # took every credentialed client down at the first request, and it reads as a
        # transport/credential fault rather than a constructor mistake.
        client_info=Implementation(name="tortoise-mcp-client", version="0.1.0"),
        auto_initialize=True,
    )
    return _GuardedClient(raw, provider)


class _GuardedClient:
    """A fastmcp Client whose failures come back as this module's named refusals.

    Classification happens on the way OUT of the session (where the exception is
    known), and so does the withheld-credential warning for a call that
    SUCCEEDED — the two states a caller cannot otherwise tell apart.
    """

    def __init__(self, client, provider: _BearerProvider) -> None:
        self._client = client
        self._provider = provider

    def __getattr__(self, name):
        return getattr(self._client, name)

    async def __aenter__(self):
        # `auto_initialize=True` means the FIRST request happens HERE, so this is
        # where a rejected credential surfaces — not in `__aexit__`.
        try:
            await self._client.__aenter__()
        except BaseException as raised:
            # A failed enter has nothing to close; the refusal is what matters.
            with contextlib.suppress(BaseException):
                await self._client.__aexit__(type(raised), raised, raised.__traceback__)
            _classify_failure(raised, self._provider)
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        result = False
        teardown_failed = False
        if exc is None:
            try:
                result = await self._client.__aexit__(exc_type, exc, tb)
            except BaseException as raised:
                # A close/session-termination failure AFTER a successful body must
                # not be swallowed: `status()` would report `ok` for a probe whose
                # teardown failed — a false PASS, not a benign one.
                exc = raised
                teardown_failed = True
        else:
            # The library re-raises the body's error here; whichever instance
            # arrives, it is the one that must be classified.
            try:
                await self._client.__aexit__(exc_type, exc, tb)
            except BaseException as raised:
                exc = raised
        if exc is not None:
            _classify_failure(exc, self._provider)
            if teardown_failed:
                raise exc
        else:
            _announce_withheld(self._provider)
        return result


def _url(provider: _BearerProvider) -> str:
    """The endpoint actually used by the last attempt (else the live one)."""
    return provider.sent.url if provider.sent else mcp_url()


def _run(coro):
    """Run an async fastmcp call from sync code (script-friendly)."""
    return asyncio.run(coro)


def _announce_withheld(provider: _BearerProvider) -> None:
    """Warn once when a call SUCCEEDED with a credential that was withheld.

    Nothing failed, so there is no refusal to raise — but the operator is running
    on a misconfiguration that bites the moment the endpoint requires a key. The
    message names the sources and both endpoints, never the credential VALUE.
    """
    if provider.withheld is None:
        return
    _warn_once(
        "withheld",
        f"MCP credential from {provider.withheld.source} was NOT sent: it belongs "
        f"to {provider.withheld.url}, and this client talks to {provider.url}. "
        f"This call succeeded unauthenticated; it will fail as soon as the "
        f"endpoint requires a key.",
    )


def _run_guarded(coro, provider: _BearerProvider):
    """`_run`, with a credential fault re-raised as its NAMED refusal."""
    try:
        result = _run(coro)
    except (MCPKeyEmptyError, MCPCredentialHostMismatchError,
            MCPCredentialNotCarriedError, MCPConnectionDeniedError):
        raise
    except Exception as exc:  # noqa: BLE001, RUF100
        _classify_failure(exc, provider)
        raise
    _announce_withheld(provider)
    return result


def get_client():
    """Build a fastmcp Client bound to the resolved endpoint, with live auth.

    The ENDPOINT is fixed for this client's life (a transport takes a URL); the
    CREDENTIAL is not. When the two stop agreeing — the credential's co-sourced
    host is no longer this client's — the provider withholds it and the failure is
    reported as `MCPCredentialHostMismatchError` rather than sent.
    """
    return _client(_BearerProvider(resolve_connection().url))


def status() -> dict[str, Any]:
    """Connectivity + surface probe. Never raises.

    Returns {"status": "ok", "url": ..., "tools": N} when reachable,
    {"status": "unconfigured", "url": ..., "error": "MCP-KEY-EMPTY: …"} when the
    endpoint demands a credential the client does not have (the recorded
    `unconfigured` term — a set-up gap, not an outage, #3805), else
    {"status": "tortoise_unavailable", "url": ..., "error": ...}.
    """
    provider = _BearerProvider(resolve_connection().url)

    async def _probe() -> dict[str, Any]:
        async with _client(provider) as client:
            tools = await client.list_tools()
        return {"status": "ok", "url": _url(provider), "tools": len(tools)}

    try:
        return _run_guarded(_probe(), provider)
    except MCPOAuthTransientError as exc:
        # A configured OAuth client whose refresh endpoint is temporarily
        # unreachable is an OUTAGE, not an unconfigured client.
        _logger.debug("tortoise unavailable: %s", exc)
        return {"status": _UNAVAILABLE, "url": _url(provider), "error": str(exc)}
    except (MCPKeyEmptyError, MCPCredentialHostMismatchError,
            MCPCredentialNotCarriedError, MCPConnectionDeniedError) as exc:
        # Both are CONFIGURATION facts, not outages: report them under the recorded
        # `unconfigured` term so a caller's exit code (4 — a set-up gap) cannot
        # read as "the store is down" (3).
        _logger.debug("tortoise unconfigured: %s", exc)
        return {"status": STATUS_UNCONFIGURED, "url": _url(provider), "error": str(exc)}
    except Exception as exc:  # noqa: BLE001, RUF100
        _logger.debug("tortoise unavailable: %s", describe_failure(exc, provider))
        return {
            "status": _UNAVAILABLE,
            "url": _url(provider),
            "error": describe_failure(exc, provider),
        }


def available() -> bool:
    """True when the daemon is reachable (status probe)."""
    return status().get("status") == "ok"


def list_tools() -> list[str]:
    """Names of the tools exposed by the daemon (registry surface)."""
    provider = _BearerProvider(resolve_connection().url)

    async def _list() -> list[str]:
        async with _client(provider) as client:
            tools = await client.list_tools()
        return [t.name for t in tools]

    return _run_guarded(_list(), provider)


def refusal_message(error: BaseException | str) -> str | None:
    """The message, when `error` is one of the surface's DESIGNED refusals.

    Since #11153 the server flags a refused tool call with `isError: true`, and a
    fastmcp `Client` is built with `raise_on_error=True` by default — so a refusal
    reaches a caller as a raised `ToolError` BEFORE any payload can be inspected.
    A caller that must keep a refusal distinct from a CRASH therefore needs the
    classification at the boundary that raises, which is here: this module owns
    `call_tool`, and two callers (`client/tortoise_client/cli.py`,
    `tools/curate_graph.py`) each needed it. One owner, no second copy.

    TWO designed refusal SHAPES arrive as a `ToolError`.

    * a `_safe` / `_quota_gated` refusal ships a JSON error envelope
      (`{"error": "Team points limit reached …", "code": -32006}`), matched by
      parsing the text;
    * a PROSE refusal, with no envelope at all: the transport wait-bound pair
      (`-32009`) and its WRITE arm — three texts that say OPPOSITE things about
      whether a write can be in flight, so the text itself is handed back for the
      caller to branch on — plus the graph-lookup MARGIN arm and the sensitive-op
      rate-limit (429).

    `tortoise.mcp_auth.REFUSAL_PROSE_MESSAGES` is the ONE list of the prose ones, so
    a reworded message cannot silently re-open the crash bucket. ⛔ HOW each family is
    kept in sync differs, and the difference is stated rather than implied: the
    wait-bound, margin, rate-limit and AUTHZ producers write the named CONSTANT, and
    their pins DRIVE the producer (measured: reverting one to inline prose reds the
    suite); the graph-target family is prose written literally in `mcp_auth`
    (`_retarget_refusal`, the resolver), so its pin asserts against that module's own
    functions where they exist and against the registered lead otherwise — a reword
    there is a maintenance task, not a silent regression, because the lead and the
    sentence live in the same file. ⛔ Naming each wait-bound arm explicitly (rather
    than leaning on their shared 60-char opening) is a PIN, not a fix: they agree today
    only by prefix coincidence (pinned by
    `test_every_wait_bound_prose_arm_is_a_designed_refusal`).

    A server-side CRASH's text is prose too (`Error calling tool: TypeError: …`)
    and matches neither arm — returns None, so a driver that pages on "the run
    crashed" is not silenced by a refusal verdict (#11153 review round 3, P2).
    """
    text = error if isinstance(error, str) else str(error)
    if not text:
        return None
    # Imported LAZILY: `tortoise.mcp_auth` imports fastmcp at module level, and
    # this module stays importable without fastmcp (script callers degrade
    # gracefully). The prose lives there — one source, not copied here.
    try:
        from tortoise.mcp_auth import REFUSAL_PROSE_MESSAGES, REFUSAL_PROSE_PHRASES
    except Exception:  # fastmcp absent; there is no client here to refuse anything
        pass
    else:
        for prose in REFUSAL_PROSE_MESSAGES:
            # `startswith` and not equality: a wrapped message keeps its prefix,
            # and the refusal prose itself is the leading sentence either way.
            # Every entry is prose with a STABLE lead (the rate-limit lead is a
            # lead by construction), so the prefix is the message's identity.
            if text.startswith(prose[:60]):
                return text
        for phrase in REFUSAL_PROSE_PHRASES:
            # The arms whose VARIABLE comes first (`No graph {ref!r} is reachable …`):
            # their identity is interior, and a lead that stopped at the variable
            # would match neighbours — the measured false-positive class that removed
            # the bare `"Graph "` lead. `in`, not `startswith`, for exactly those.
            if phrase in text:
                return text
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, dict) and isinstance(payload.get("error"), (str, dict)):
        return text
    return None


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Call an MCP tool (e.g. tortoise_create_point) and return its result.

    ⛔ Raises `fastmcp.exceptions.ToolError` for ANY tool-level ERROR RESULT, not only for
    transport/auth failure (#11153). The hosted surface flags a refused call with
    `isError: true` — a quota refusal (`-32006`), a `_safe` validation refusal, a
    wait-bound expiry (`-32009`), an auth rejection — and fastmcp's client is built with
    `raise_on_error=True` by default, so that refusal arrives as a RAISED `ToolError` and
    never reaches the caller as a payload. `normalise_tool_result` therefore cannot see it.
    `refusal_message()` in this module is the ONE classifier for "is this text a DESIGNED
    refusal or a crash?", so a consumer distinguishes the two the same way this module's
    other callers do instead of re-deriving the shapes a fourth time.

    ⚠️ **`ToolError` carries `result.content[0].text` ONLY** (measured:
    `fastmcp/client/mixins/tools.py`, `if result.isError and raise_on_error: msg =
    result.content[0].text` → `raise ToolError(msg)`). So how much of the refusal survives
    depends on its shape:

    * a `_safe` refusal puts the whole JSON error dict in `content[0].text`
      (`{'error': …, 'code': -32006}`), so catch `ToolError` and hand its text to
      `refusal_message()`;
    * a **wait-bound** refusal (`-32009`) puts digit-free PROSE there
      (`mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE`) and the machine-readable half in
      `structured_content`/`meta` — so `code`, `data.retry_after`, `retry_safe` and
      `committed` are **discarded** by `raise_on_error=True`. A caller that needs those
      must go through `get_client()` and call `client.call_tool(..., raise_on_error=False)`.

    Also raises on transport failure, and `MCPKeyEmptyError` when an auth rejection leaves
    no credential resolved. A PROTOCOL-level failure (arguments that violate the tool's
    schema) raises `McpError`, not `ToolError` — that is a different path.

    ⚠️ `available()` answers REACHABILITY only — it cannot pre-empt a tool-level refusal, so
    "call `available()` first" is not a substitute for handling `ToolError`.
    """
    provider = _BearerProvider(resolve_connection().url)

    async def _call() -> Any:
        async with _client(provider) as client:
            return await client.call_tool(name, arguments or {})

    return _run_guarded(_call(), provider)
