#!/usr/bin/env python3
"""Client-dist transport gate: the declared `fastmcp-slim[client]` can DRIVE this driver.

⛔ WHY THIS FILE EXISTS (#15310). The acceptance gate used to prove only that
`import tortoise.mcp_client` works — and `tortoise/mcp_client.py` imports
`fastmcp` LAZILY, so that import never touches the fastmcp client surface. The
`fastmcp-slim[client]` pin was therefore bumped a protocol major with this dist's
transport silently incompatible and **every** leg green: the transport moved to
`httpx2`, the driver's auth object was an `httpx` v0 `Auth`, and `httpx2`'s
`_build_auth` accepted neither an `Auth` of the other generation nor a
non-callable — so every MCP call raised `TypeError: Invalid "auth" argument`
before a request left the process.

WHAT IT ASSERTS, and why each arm can actually fail:

  1. The auth object is a CALLABLE — the one documented auth shape both httpx
     generations accept (each wraps it in its own `FunctionAuth`) — and the
     transport client this dist's pin builds accepts it.
  2. The callable APPLIES the resolved credential (shape without behaviour is
     the same dead client, arrived at from the other side).
  3. A full connection attempt through fastmcp's OWN client gets as far as the
     NETWORK: pointed at a closed port, the driver must fail with a CONNECTION
     error. That is the arm that catches BOTH bump-time breakages at once — a
     pre-fix auth object fails with `TypeError`, and a `client_info` dict fails
     with `AttributeError: 'dict' object has no attribute 'model_dump'` (mcp
     2.x calls `.model_dump()`; mcp 1.x tolerated the dict). Neither reaches the
     socket, which is exactly what a connection failure proves.

No server is started: the client extra deliberately ships no server support, and
every one of these failures happens before the first byte is sent.
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile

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


def _cause_chain(exc: BaseException) -> list[BaseException]:
    """The exception's cause/context chain, BOUNDED — a re-raised exception can
    point at itself, and an unbounded walk over that hangs the gate (measured:
    the pre-fix `TypeError` from inside httpx2 looped, and the gate never
    returned instead of reporting the failure)."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 25:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _is_connection_failure(exc: BaseException) -> bool:
    chain = _cause_chain(exc)
    refused = (ConnectionRefusedError, ConnectionError)
    transport_errors = ("ConnectError", "NetworkError", "TransportError")
    return any(
        isinstance(link, refused)
        or type(link).__name__ in transport_errors
        for link in chain
    )


def main() -> int:
    venv = os.environ.get("VENV", "")
    failures: list[str] = []

    def fail(message: str) -> None:
        """Record AND print — a gate that buffers its reasons until the end
        interleaves them with the OK lines and reads out of order."""
        failures.append(message)
        print(f"FAIL {message}", file=sys.stderr, flush=True)

    import tortoise.mcp_client as mcp_client

    # ⛔ THE TRANSPORT LIBRARY IS CHOSEN BY THE PIN, so this gate must not hard-code
    # one generation (#15310). fastmcp 4.x builds an `httpx2` client and 3.x an
    # `httpx` v0 one, and this script runs inside the CLIENT venv built from
    # `client/pyproject.toml` — so `httpx2` is present exactly when the pin is 4.x.
    # A bare `import httpx2` here (the first cut) died with an unhandled
    # `ModuleNotFoundError` and no verdict the moment the pin sat on the 3.x line,
    # which `set -euo pipefail` in verify_client.sh turns into a red leg that names
    # nothing. Arms 1 and 2 below are written against `transport`, so both run on
    # either pin; only arm 1's library half is pin-dependent.
    try:
        import httpx2 as transport
    except ImportError:  # a pin on the fastmcp 3.x line builds an httpx v0 client
        import httpx as transport

    if venv and not mcp_client.__file__.startswith(venv):
        print(f"FAIL the driver imported from outside the venv wheel: {mcp_client.__file__}",
              file=sys.stderr)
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

    # 1. The auth OBJECT — the shape both httpx generations accept.
    if not callable(provider):
        fail(
            "the driver's auth provider is not callable, so the transport this dist "
            "declares (chosen by the fastmcp-slim[client] pin) rejects it with "
            "`TypeError: Invalid \"auth\" argument` on every call")
    else:
        try:
            client = transport.AsyncClient(auth=provider)
        except TypeError as exc:
            fail(f"{transport.__name__} refused the driver's auth object: {exc}")
        else:
            print(f"OK  auth object accepted by {transport.__name__} "
                  f"({transport.__version__}), "
                  f"wrapped as {type(client._auth).__name__}", flush=True)

    # 2. …and it does the JOB, not just the type.
    request = transport.Request("POST", url)
    try:
        returned = provider(request)
    except Exception as exc:
        fail(f"the auth callable raised: {type(exc).__name__}: {exc}")
    else:
        if returned is not request:
            fail("the auth callable did not return the request")
        if request.headers.get("authorization") != "Bearer tt_client_gate":
            fail(
                "the auth callable did not apply the resolved credential — a client "
                "that connects and sends no Authorization cannot authenticate")
        else:
            print("OK  auth callable applies the resolved credential", flush=True)

    # 3. A REAL connection attempt through fastmcp's own client. The endpoint is
    #    a closed port on purpose: reaching it proves the transport built its
    #    client and the session, i.e. the whole chain the bump broke.
    try:
        mcp_client.list_tools()
    except BaseException as exc:
        if _is_connection_failure(exc):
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

    if failures:
        return 1
    print("OK  tortoise-client's declared transport drives the driver", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
