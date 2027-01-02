#!/usr/bin/env python3
"""Client-dist transport gate: the declared `fastmcp-slim[client]` can DRIVE this driver.

⛔ WHY THIS FILE EXISTS (#15310). The acceptance gate used to prove only that
`import tortoise.mcp_client` works — and `tortoise/mcp_client.py` imports
`fastmcp` LAZILY, so that import never touches the fastmcp client surface. The
`fastmcp-slim[client]` pin was therefore bumped across a transport change with
this dist's driver silently incompatible and **every** leg green: the transport
moved from `httpx` v0 to `httpx2` (a separate distribution whose `Auth` base is
a DIFFERENT class), and the driver's provider inherited from the old one — so
every MCP call failed with `RuntimeError: Client failed to connect: Invalid
"auth" argument` (fastmcp wraps the transport's `TypeError`) before a request
left the process.

WHAT IT ASSERTS, and why each arm can actually fail:

  1. The driver's provider is an `Auth` of the fork the INSTALLED fastmcp
     validates `Client(auth=…)` against — the exact pairing `_client()` refuses
     a mismatch on. The fork is resolved from `fastmcp.client.transports.http`,
     never assumed: this gate must run on whatever `fastmcp-slim[client]` the
     dist declares, and pinning a generation here would make the gate fail to
     START on a legitimate pin (a red that grades nothing) — or, if the import
     were swallowed, pass without grading.
  2. The provider APPLIES the resolved credential (`auth_flow` is a generator;
     drive it) — shape without behaviour is the same dead client, arrived at
     from the other side.
  3. A full connection attempt through fastmcp's OWN client gets as far as the
     NETWORK: pointed at a closed port, the driver must fail with a CONNECTION
     error. That is the arm that catches the bump-time breakages at once — both
     surface as `RuntimeError: Client failed to connect: …`, with the cause being
     `TypeError: Invalid "auth" argument` for a mismatched auth fork, and
     `AttributeError: 'dict' object has no attribute 'model_dump'` for a
     `client_info` dict (mcp 2.x calls `.model_dump()`; mcp 1.x tolerated the
     dict). Neither reaches the socket: both fail during connect, before a request
     is sent. That is what separates them from the healthy path, where the SAME
     closed port yields a CONNECTION error raised by the network layer.
  4. THE WIRE — the provider actually ATTACHES the resolved credential to the
     request. Arms 1-3 grade the provider and the transport path, but none of them
     observes a credential leaving the process, so a `_client()` that dropped
     `auth=provider` passed all three while sending NO credential on every real call
     (measured: that mutant was green through arm 3). This arm points the endpoint at
     a socket this script binds and grades the bytes that arrive.

No SERVER is started: the client extra deliberately ships no server support, so
arms 1-3 fail before the first byte is sent. Arm 4 is the deliberate exception and
it IS the point — its only listener is a bare socket this script owns, standing in
for a server solely to observe the credential ON the wire.
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
from collections import deque

# ⛔ The script's OWN DIRECTORY is sys.path[0], and it contains `tortoise/` and
# `tortoise_client/` (the client dist's own packages), so an unscrubbed run grades
# a SOURCE TREE instead of the installed wheel — the same shadowing that made this
# gate vacuous once already (PR #1313 conf 88). Drop it before importing.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [
    entry for entry in sys.path
    if os.path.abspath(entry or os.getcwd()) != _HERE
]


def _closed_port() -> int:
    """A port nothing listens on (bind to 0, read it, close)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_MAX_EXCEPTION_NODES = 25
_DISQUALIFYING_ERRORS = (TypeError, AttributeError, ImportError)
_TRANSPORT_ERROR_NAMES = ("ConnectError", "NetworkError", "TransportError")


def _walk_exceptions(
    exc: BaseException, limit: int = _MAX_EXCEPTION_NODES
) -> tuple[list[tuple[BaseException, bool, bool]], bool]:
    """Walk reachable cause, context, and singleton-group exceptions.

    Returns ``(entries, truncated)`` where each entry is
    ``(exception, via_context, untrusted)``. Cycles are broken by object
    identity, and exhausting ``limit`` with unvisited nodes remaining marks
    ``truncated=True`` so callers fail closed rather than certifying an
    uninspected tail.

    ``via_context`` marks a node reached through a ``__context__`` link — the
    implicit chain a run loop ALSO uses for its own cleanup noise — and
    ``untrusted`` marks one reached across a SUPPRESSED context (``raise …
    from None``), where the raiser deliberately cut the chain: such a node can
    still DISQUALIFY, but it cannot prove the failure was a transport one.
    """
    entries: list[tuple[BaseException, bool, bool]] = []
    queued: set[int] = {id(exc)}
    pending: deque[tuple[BaseException, bool, bool]] = deque([(exc, False, False)])
    while pending:
        if len(entries) >= limit:
            return entries, True
        current, via_context, untrusted = pending.popleft()
        entries.append((current, via_context, untrusted))

        # FastMCP 4.2.10 translates ConnectTimeout into MCPError, leaving
        # the original transport exception in the task group's sole child.
        # Always inspect the group's own cause/context too, and never
        # descend into a non-singleton group (a mixed group cannot prove
        # every failure was network-related).
        next_links: list[tuple[BaseException, bool, bool]] = []
        if isinstance(current, BaseExceptionGroup) and len(current.exceptions) == 1:
            next_links.append((current.exceptions[0], via_context, untrusted))
        if current.__cause__ is not None:
            next_links.append((current.__cause__, False, untrusted))
        if current.__context__ is not None:
            next_links.append((
                current.__context__,
                True,
                untrusted or bool(current.__suppress_context__),
            ))
        for nxt, nxt_via_context, nxt_untrusted in next_links:
            nxt_id = id(nxt)
            if nxt_id not in queued:
                queued.add(nxt_id)
                pending.append((nxt, nxt_via_context, nxt_untrusted))
    return entries, False


def _cause_chain(exc: BaseException) -> list[BaseException]:
    """The exception's bounded cause/context/singleton-group walk."""
    entries, _ = _walk_exceptions(exc)
    return [node for node, _, _ in entries]


def _is_connection_failure(exc: BaseException, fork) -> bool:
    entries, truncated = _walk_exceptions(exc)
    if truncated:
        return False
    saw_transport = False
    for link, via_context, untrusted in entries:
        if isinstance(link, _DISQUALIFYING_ERRORS):
            return False
        if isinstance(link, BaseExceptionGroup) and len(link.exceptions) != 1:
            return False
        # A cancellation, interrupt or process termination is not a transport
        # failure when it PROPAGATED (the raised exception, or an explicit
        # `__cause__`/group child). Reached only through `__context__`, the
        # same BaseExceptions are the run loop's cancel-scope cleanup, which
        # rides along every HEALTHY closed-port failure (measured on fastmcp
        # 4.2.10: three CancelledError links in the healthy chain), so there
        # they neither prove nor disprove the transport.
        if not isinstance(link, Exception) and not via_context:
            return False
        if not untrusted and (
            isinstance(link, (ConnectionError, fork.ConnectTimeout))
            or type(link).__name__ in _TRANSPORT_ERROR_NAMES
        ):
            saw_transport = True
    return saw_transport


def _transport_fork():
    """The httpx fork the INSTALLED fastmcp validates `Client(auth=…)` against.

    Read off the transport module that fastmcp itself imported, exactly as
    `_client()` does — `httpx2` on fastmcp 4, `httpx` on fastmcp 3. Returns
    `(module, None)` or `(None, why)`; the caller fails closed on the latter.
    """
    from fastmcp.client.transports import http as transport_module

    fork = (getattr(transport_module, "httpx2", None)
            or getattr(transport_module, "httpx", None))
    if fork is None:
        return None, (
            "fastmcp.client.transports.http binds neither `httpx2` nor `httpx`, so "
            "the auth fork the installed fastmcp validates against cannot be "
            "determined — this gate would be guessing")
    return fork, None


def main() -> int:
    venv = os.environ.get("VENV", "")
    failures: list[str] = []

    def fail(message: str) -> None:
        """Record AND print — a gate that buffers its reasons until the end
        interleaves them with the OK lines and reads out of order."""
        failures.append(message)
        print(f"FAIL {message}", file=sys.stderr, flush=True)

    import tortoise.mcp_client as mcp_client

    if venv and not mcp_client.__file__.startswith(venv):
        print(f"FAIL the driver imported from outside the venv wheel: {mcp_client.__file__}",
              file=sys.stderr)
        return 1

    fork, unresolved = _transport_fork()
    if unresolved:
        fail(unresolved)
        return 1

    port = _closed_port()
    url = f"http://127.0.0.1:{port}/mcp"
    # Isolate the credential source: an env key for THIS url, and a HOME with no
    # stored credential (the acceptance venv is clean, but the runner's is not).
    home = tempfile.mkdtemp()
    os.environ["HOME"] = home
    os.environ["TORTOISE_MCP_URL"] = url
    os.environ["TORTOISE_API_KEY"] = "tt_client_gate"

    provider = mcp_client._BearerProvider(url)

    # 1. The pairing `_client()` enforces: OUR provider must be an Auth of the
    #    fork the installed fastmcp validates against.
    if not isinstance(provider, fork.Auth):
        fail(
            "the driver's auth provider subclasses a DIFFERENT httpx fork than the "
            f"installed fastmcp validates against ({fork.__name__}.Auth), so every "
            "call would be refused with `TypeError: Invalid \"auth\" argument`")
    else:
        print(f"OK  auth provider is a {fork.__name__}.Auth, the base the installed "
              f"fastmcp validates against", flush=True)

    # 2. …and it does the JOB, not just the type. `auth_flow` is a GENERATOR: it
    #    applies the credential as it is driven, so consuming it is the test.
    #    ⛔ FAIL CLOSED if this fork binds no `Request`: arm 3 dials a CLOSED port and
    #    passes on any connection-level failure, so it grades the transport PATH and
    #    not the credential. Arm 2 is the narrower, IN-PROCESS signal — the
    #    `auth_flow` emits the credential at all — while arm 4 is the end-to-end proof
    #    that it reaches the wire (arm 4 is what fails a driver sending no
    #    `Authorization`), so the two grade different things and neither is redundant.
    #    An arm this gate cannot run is a refusal, not a pass.
    try:
        request = fork.Request("POST", url)
    except Exception as exc:
        fail(
            f"{fork.__name__} binds no usable `Request`, so the credential arm cannot "
            f"be graded ({type(exc).__name__}: {exc}) — refusing to pass an ungraded arm")
        request = None
    if request is not None:
        try:
            list(provider.auth_flow(request))
        except Exception as exc:
            fail(f"the auth flow raised: {type(exc).__name__}: {exc}")
        else:
            if request.headers.get("authorization") != "Bearer tt_client_gate":
                fail(
                    "the auth flow did not apply the resolved credential — a client "
                    "that connects and sends no Authorization cannot authenticate")
            else:
                print("OK  auth flow applies the resolved credential", flush=True)

    # 3. A REAL connection attempt through fastmcp's own client. The endpoint is
    #    a closed port on purpose: reaching it proves the transport built its
    #    httpx client and the session, i.e. the whole chain the bump broke.
    try:
        mcp_client.list_tools()
    except BaseException as exc:
        if _is_connection_failure(exc, fork):
            print(f"OK  transport reached the network layer (closed port): "
                  f"{type(exc).__name__}", flush=True)
        else:
            fail(
                "the client failed BEFORE the transport, i.e. the driver is "
                f"incompatible with the declared fastmcp-slim[client] pin: "
                f"{type(exc).__name__}: {str(exc)[:300]}")
    else:
        fail(
            f"a call to a CLOSED port ({url}) unexpectedly succeeded — the gate "
            "cannot grade the transport")

    # 4. THE WIRE — grade the credential ATTACHED TO THE CLIENT, not only the
    #    provider object. Arms 1-3 grade the provider and the transport path; none of
    #    them observes the provider actually reaching a request, so a `_client()`
    #    that dropped `auth=provider` passed all three while sending NO credential on
    #    every real call (measured: that mutant was green through arm 3). Listen on a
    #    socket, point the endpoint at it, and grade the bytes that arrive.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(60)
        wire_port = listener.getsockname()[1]
        os.environ["TORTOISE_MCP_URL"] = f"http://127.0.0.1:{wire_port}/mcp"
        received = bytearray()

        def _capture() -> None:
            """Read the request HEAD off one accepted connection, then hang up."""
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(30)
                try:
                    while len(received) < 65536:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        received.extend(chunk)
                        if b"\r\n\r\n" in received:
                            break
                except OSError:
                    pass

        watcher = threading.Thread(target=_capture, daemon=True)
        watcher.start()
        try:
            mcp_client.list_tools()
        except BaseException:  # the server hangs up; the captured bytes are the subject
            pass
        finally:
            watcher.join(timeout=60)
    finally:
        listener.close()

    wire = bytes(received).lower()
    if b"authorization: bearer tt_client_gate" in wire:
        print("OK  the credential reaches the WIRE — the client is wired to the provider",
              flush=True)
    else:
        fail(
            "the client sent no `Authorization: Bearer tt_client_gate` on the wire, so the "
            "provider is not attached to the client `_client()` builds and every real call "
            f"would be unauthenticated (captured {len(received)} bytes of the request head)")

    if failures:
        return 1
    print("OK  tortoise-client's declared transport drives the driver", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
