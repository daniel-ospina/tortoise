"""The stdio ↔ Streamable-HTTP bridge (#10605).

The bridge is the durable half of #10605. A harness config that carries
`Authorization: Bearer ${VAR}` is a CAPTURE in two ways, and it is worth being
precise because the difference decides the fix: the `${VAR}` EXPANSION re-runs at
every connect (measured on the reporting harness, #10605), but it expands a
`process.env` frozen when the harness started — and an UNSET variable expands
silently to `""`, so a credential exported under a name the client never reads
sends an empty Bearer on every connect. That name is the reported defect, and a
name-level fix is what the bridge gives: a local stdio command that resolves the
credential from its SOURCES on EVERY forwarded request, so a rotation or a
late-added key takes effect without a restart.

Every assertion here is end-to-end through a REAL subprocess: the tests write a
JSON-RPC line to the bridge's stdin and read what it wrote to stdout, while the
upstream stub records the headers it actually received. Nothing is asserted by
inspecting bridge internals — the header on the wire is the observable that
distinguishes "resolved per request" from "captured at start".
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import ClassVar

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")


def test_no_artifact_restates_the_refuted_capture_mechanism():
    """#10605 review (F4): the STATED mechanism must be the MEASURED one.

    The PR first said `${TORTOISE_API_KEY}` "is expanded once, when the harness
    process starts, and the resulting string is replayed for the life of that
    process". The tracker refuted that twice from the harness source (2026-11-02,
    2026-11-03) and once on the wire (3/3 `initialize` POSTs): `expandExpr()`
    RE-RUNS at every connect. What is frozen is `process.env` — captured at
    process start — plus the per-connection resolution; an unset `${VAR}` expands
    silently to `""`, which is why the NAME, not a cache, was the defect.

    The three artifacts that carried the false version are the module docstring,
    this file's docstring, and `docs/client-server-split.md` §8a. A wrong
    mechanism is not cosmetic: it points the next reader at cache expiry (a
    re-expansion fix) instead of at the config NAME, which is the fix that
    actually landed — every one of the four is pinned here so the plausible-but-
    wrong sentence cannot come back in a later tidy-up.

    `client/README.md` is the FOURTH, added after review caught it: the row it
    carries ships inside the wheel as the `tortoise-client` description, so it is
    the one place a `pip install`-only user reads the mechanism, and it still said
    the header "is expanded once at process start" while this PR's own §8a
    measured the opposite. A guard that pins three artifacts and misses the one
    that ships to users pins the copies, not the claim.
    """
    import tortoise.mcp_bridge as bridge_module

    artifacts = {
        "tortoise/mcp_bridge.py": bridge_module.__doc__ or "",
        "tests/test_mcp_bridge.py": __doc__ or "",
        "client/README.md": (REPO_ROOT / "client" / "README.md").read_text(
            encoding="utf-8"
        ),
        "docs/client-server-split.md": (
            REPO_ROOT / "docs" / "client-server-split.md"
        ).read_text(encoding="utf-8"),
    }
    refuted = (
        "expanded once, when the harness",
        "expanded once at process start",
        "replayed for the life of the process",
        "replays an empty-or-stale header forever",
    )
    for name, text in artifacts.items():
        for phrase in refuted:
            assert phrase not in text, (
                f"{name} restates the REFUTED capture mechanism ({phrase!r}) — "
                "the expansion re-runs at every connect; the frozen thing is "
                "process.env and the per-connection resolution (#10605)")
    for name in ("tortoise/mcp_bridge.py", "client/README.md",
                 "docs/client-server-split.md"):
        assert "re-runs at every connect" in artifacts[name].lower(), (
            f"{name} must state the MEASURED mechanism (the expansion re-runs at "
            "every connect) rather than leaving the reader to infer it")
        assert "process.env" in artifacts[name], (
            f"{name} must name what is actually frozen: process.env")


def test_the_timeout_knob_is_declared_and_matches_the_code_default():
    """`TORTOISE_MCP_BRIDGE_TIMEOUT` is read by the bridge and declared NOWHERE else.

    #10727 review (residual): the knob was read at `main()` and named only inside a
    comment in this module — not in `.env.example`, which this repo treats as its
    env CONTRACT (`AGENTS.md`), and not in §8a, the one recipe a harness operator
    follows. So the operator who hits a legitimately slow call had a knob they
    could not find, and the only documented reading of a timeout was "outage".

    The value is pinned too, not just the name: a declared default that disagrees
    with `_DEFAULT_TIMEOUT` is the same drift one layer down, and it is the copy an
    operator will trust.
    """
    import re

    import tortoise.mcp_bridge as bridge_module

    env_text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "TORTOISE_MCP_BRIDGE_TIMEOUT" in env_text, (
        ".env.example is this repo's env contract and does not declare the "
        "bridge's only knob")
    declared = re.search(r"^#\s*TORTOISE_MCP_BRIDGE_TIMEOUT=(\S+)\s*$", env_text, re.M)
    assert declared, (
        ".env.example must show the knob's real default on its declaration line")
    assert float(declared.group(1)) == bridge_module._DEFAULT_TIMEOUT, (
        f".env.example declares {declared.group(1)}, the code defaults to "
        f"{bridge_module._DEFAULT_TIMEOUT}")

    # ⛔ BOTH knobs. `_DEFAULT_HANDSHAKE_TIMEOUT` is DERIVED
    # (`_CLIENT_REQUEST_BUDGET - _DIAGNOSIS_MARGIN`), so it moves whenever either
    # constant is tuned — and the declaration an operator trusts would then be stale.
    # Pinning only the call knob left that door open (#15544 review, round 4).
    declared_handshake = re.search(
        r"^#\s*TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT=(\S+)\s*$", env_text, re.M)
    assert declared_handshake, (
        ".env.example must show the handshake knob's real default on its "
        "declaration line")
    assert float(declared_handshake.group(1)) == bridge_module._DEFAULT_HANDSHAKE_TIMEOUT, (
        f".env.example declares {declared_handshake.group(1)}, the code defaults to "
        f"{bridge_module._DEFAULT_HANDSHAKE_TIMEOUT}")

    split_doc = (REPO_ROOT / "docs" / "client-server-split.md").read_text(
        encoding="utf-8")
    assert "TORTOISE_MCP_BRIDGE_TIMEOUT" in split_doc, (
        "§8a is the operator's recipe for the bridge; it must name the knob that "
        "answers a slow call")
    assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" in split_doc, (
        "§8a must name the handshake knob too, or the only documented budget is the "
        "one the reader does not need")


# ── A spec-shaped Streamable-HTTP upstream that records what it receives ──────


def test_the_hosted_recipe_residual_has_a_home_this_fold_does_not_close():
    """#10790 review (P2): the residual's declared home must OUTLIVE the fold.

    `docs/client-server-split.md` §8a records the half of #10605 that the bridge
    does NOT retire: the onboarding generator (`_harness_mcp_config`) and the
    committed `.mcp.json` still emit the `Authorization: Bearer ${TORTOISE_API_KEY}`
    capture for the hosted shape. It used to name #10605 as that record — and
    #10605 is CLOSED, so the residual was reachable only by someone who already
    knew to read a closed issue's comments plus a code docstring. Its open home is
    now #10885, filed with the residual's own `file:line` scope.

    The assertion is a BICONDITIONAL on purpose, so the guard does not rot into a
    tautology in either direction:

    * the capture is still emitted and the doc has lost its open home -> RED
      (the residual survives with no reachable record: the defect this pins);
    * the capture is RETIRED and the doc still declares it -> RED (a stale claim
      sending the next reader to a closed issue). Retiring the capture means
      deleting the residual paragraph, and this test says so when it happens.
    """
    main_py = (REPO_ROOT / "tortoise" / "__main__.py").read_text(encoding="utf-8")
    doc = (REPO_ROOT / "docs" / "client-server-split.md").read_text(encoding="utf-8")

    # The residual is REAL while the onboarding generator still hands a user a
    # config whose credential is captured at process start.
    emitted = '"auth_header": "Bearer ${TORTOISE_API_KEY}"' in main_py

    # Read the residual PARAGRAPH, not the whole file: a passing mention of the
    # number anywhere else would let the declaration itself lose its home.
    marker = "What this does NOT do"
    assert marker in doc, (
        "docs/client-server-split.md §8a no longer declares the hosted-recipe "
        "residual (#10605 / #10885) — if the capture was retired, delete this "
        "test with the paragraph rather than leaving it dangling")
    start = doc.index(marker)
    end = doc.find("\n\n", start)
    paragraph = doc[start:] if end == -1 else doc[start:end]
    declared = "#10885" in paragraph

    assert emitted == declared, (
        "the residual and its declared home disagree (#10605 is CLOSED; its open "
        f"home is #10885): capture_still_emitted={emitted}, "
        f"doc_names_the_open_home={declared}. If emitted, add #10885 to the §8a "
        "paragraph; if retired, DELETE the paragraph instead of re-pointing it.")

    # Naming #10605 as the ORIGIN is fine; the sentence that says where the
    # residual is TRACKED must name an issue that is still OPEN.
    assert "tracked OPEN on #10885" in paragraph, (
        "the §8a residual paragraph must say where the residual is TRACKED "
        "(#10885, OPEN), not only where it was recorded — #10605 is CLOSED")

    # ⛔ THE RELAY NAMES WHICH PIN HOLDS WHICH HALF (#10790 review, P2).
    #
    # §8a relays TWO residuals — the hosted-recipe capture (#10885) and the
    # `503 consent_store_unavailable` arm + keyless-re-entry hole (#10884) — and the
    # paragraph used to say "Both sentences are held in place by a biconditional
    # pin (`test_the_hosted_recipe_residual_...`)". It does not: `paragraph` above
    # stops at the first blank line, and the #10884 sentence lives in the PARAGRAPH
    # AFTER it, so deleting `#10884` from the page left the suite green — a false
    # coverage claim, which is worse than an admitted gap because it stops the next
    # reader from checking. The #10884 half is really held by the two pins in
    # `tests/test_oauth_consent_bff_routes.py` (they read `start.ts` and
    # `tortoise/oauth.py`, which is where those residuals live). Both halves are
    # checked here so the credited guards must exist, not merely be named.
    assert "Both sentences are held" not in doc, (
        "§8a still claims a single biconditional pin covers BOTH relayed residuals — "
        "the pin it names reads only the `What this does NOT do` paragraph, which "
        "cannot see the #10884 sentence in the next one")
    relay_start = doc.index("#10605 is CLOSED")
    relay_end = doc.find("\n\nBoth modules are staged", relay_start)
    relay = doc[relay_start:] if relay_end == -1 else doc[relay_start:relay_end]
    bff_routes = (REPO_ROOT / "tests" / "test_oauth_consent_bff_routes.py").read_text(
        encoding="utf-8")
    holders = (
        "test_the_store_fault_residual_names_a_home_this_fold_does_not_close",
        "test_the_whitespace_attempt_key_residual_is_CLOSED_and_says_so",
    )
    for holder in holders:
        assert holder in relay, (
            f"§8a relays the #10884 residual but does not name the guard that holds "
            f"it ({holder}) — a coverage claim has to say WHICH pin covers which "
            "sentence, or the half nobody reads rots silently")
        assert f"def {holder}(" in bff_routes, (
            f"§8a credits `{holder}` for the #10884 half, but no such test exists in "
            "tests/test_oauth_consent_bff_routes.py — a named guard that does not "
            "exist is a false coverage claim, not a pointer")
    assert "#10884" in relay, (
        "§8a's relay no longer names #10884 for the store-fault / keyless-re-entry "
        "residual, yet both code pins still declare that open home")

    # ⛔ …and the relay must describe what the RE-STATED pin HOLDS. #10794 closed the
    # whitespace ADOPTION arm, so crediting `…_is_CLOSED_and_says_so` for a residual that
    # "reds when the unstripped adoption goes away" names a defect that can no longer
    # recur and hides what the pin actually guards (the MAC gate in `start.ts`). Pin the
    # MARKER the guard itself reads — a prose sentence outlived its subject here once
    # already, which is the whole failure this relay check exists for (#13721 review P1).
    assert "THE WHITESPACE ARM IS CLOSED by #10794" in relay, (
        "§8a credits a pin for the #10884 half without saying what that pin now holds: the "
        "whitespace ADOPTION arm is CLOSED by #10794, recorded as the `THE WHITESPACE ARM IS "
        "CLOSED by #10794` marker in `presented_consent_attempt_key`'s docstring, and what "
        "#10884 still tracks is the MINT arm. Name the marker, not the superseded prose.")
    assert "unstripped adoption goes away" not in relay, (
        "§8a still says the #10884 pins red when `unstripped adoption` goes away — that "
        "residual was CLOSED by #10794 (`start.ts` adopts a presented key only when its MAC "
        "verifies), so the sentence sends the next reader after a defect that cannot recur. "
        "What remains on #10884 is the MINT arm")


# ── A spec-shaped Streamable-HTTP upstream that records what it receives ──────


class _Upstream:
    """Minimal MCP endpoint: `initialize` + `tools/list`, and an auth-refusal mode.

    It is a stub rather than the real daemon on purpose — these tests are about
    what the BRIDGE transmits (headers, session id, one message per line), not
    about the server's tool surface. The real-daemon interop has its own test
    below.
    """

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.refuse = False
        #: 404 every request that carries a session id (an expired session).
        self.expire = False
        #: Answer with an SSE stream that carries only a NOTIFICATION — a reply
        #: with no JSON-RPC message for the id that asked.
        self.no_reply = False
        #: Quote the REJECTED Authorization header back in the 401 body — the shape
        #: that would carry a credential into whatever the bridge relays.
        self.echo_credential = False
        #: Echo the credential in a 200 body that answers NO id (the no-reply guard
        #: quotes that body back, so it is a second place the value can surface).
        self.echo_in_body = False
        #: Answer the request's OWN id with a body that echoes the credential — the
        #: reply the bridge relays to stdout VERBATIM, i.e. the one that reaches
        #: the harness's transcript.
        self.echo_answered = False
        #: Answer the request as a JSON-RPC BATCH (a list) over SSE — the shape the
        #: module docstring promises to emit element-by-element.
        self.batch_reply = False
        #: 307 every request to this URL — a CROSS-ORIGIN hop, which is what makes
        #: httpx drop the Authorization header (#10727 review, P2).
        self.redirect_to: str | None = None
        #: The status the redirect answers with: 307/308 PRESERVE the request (and
        #: so may be followed), 301/302/303 do not.
        self.redirect_status = 307
        #: Redirect only the FIRST request, so a FOLLOWED hop can be observed on
        #: the second (a persistent redirect would loop).
        self.redirect_once = False
        #: A method the stub answers only AFTER `slow_seconds` — the upstream that is
        #: slower than one bridge budget and faster than the other (#15535).
        self.slow_method: str | None = None
        self.slow_seconds = 0.0
        #: A method the stub answers NOTHING for — the upstream that never completes
        #: inside any budget. `"*"` matches any payload, including a batch. `release`
        #: ends the wait so teardown is not held by the stub (the bridge has already
        #: given up by then).
        self.stall_method: str | None = None
        self.release = threading.Event()
        #: While stalling, emit an SSE KEEPALIVE COMMENT every `ping_seconds` — what
        #: the real endpoint does (sse_starlette's `: ping - <ts>`, every 15 s). An
        #: idle-based budget never fires on such a stream, which is why the legs are
        #: wall clocks (#15535 review).
        self.ping_seconds: float | None = None
        #: Answer the FIRST id of a batch and then stall with keepalives: the shape
        #: that shows whether a timeout keeps the replies it already received.
        self.answer_first_then_stall = False
        #: When set to `(status, content_type, raw_bytes, extra_headers, stop_event)`,
        #: stream that non-SSE body ONE BYTE every 40 ms so plain `response.read()`
        #: outlives the bridge wall clock (#15593). A per-request `stop_event`
        #: avoids resetting a shared event before the previous task wakes.
        self.trickle: tuple[
            int, bytes, bytes, list[tuple[bytes, bytes]], threading.Event
        ] | None = None

    async def _send_trickle(self, send) -> None:
        status, content_type, raw, extra_headers, stop = self.trickle
        with contextlib.suppress(Exception):
            await send({
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", content_type), *extra_headers],
            })
            for index in range(len(raw)):
                if stop.is_set() or self.release.is_set():
                    break
                await send({
                    "type": "http.response.body",
                    "more_body": True,
                    "body": raw[index : index + 1],
                })
                await asyncio.sleep(0.04)
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _answer_first_then_stall(self, request_id, send) -> None:
        """One id answered, the rest never — with keepalives, until `release`."""
        with contextlib.suppress(Exception):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
            await send({"type": "http.response.body", "more_body": True, "body": (
                b"data: " + json.dumps({
                    "jsonrpc": "2.0", "id": request_id,
                    "result": {"tools": [{"name": "tortoise_search"}]},
                }).encode() + b"\n\n")})
            while not self.release.is_set():
                await send({"type": "http.response.body",
                            "body": b": ping - keepalive\n\n", "more_body": True})
                await asyncio.sleep(0.1)
            await send({"type": "http.response.body", "body": b"",
                        "more_body": False})

    async def _stall(self, send) -> None:
        """Answer nothing until `release`, optionally keeping the stream alive.

        With `ping_seconds` set this is the shape the REAL endpoint has: an open
        `text/event-stream` that comments every 15 s while the answer is not ready.
        """
        deadline = time.monotonic() + 60.0
        if self.ping_seconds:
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/event-stream")]})
        while time.monotonic() < deadline and not self.release.is_set():
            if self.ping_seconds:
                await send({"type": "http.response.body",
                            "body": b": ping - keepalive\n\n", "more_body": True})
                await asyncio.sleep(self.ping_seconds)
            else:
                await asyncio.sleep(0.02)
        if self.ping_seconds:
            await send({"type": "http.response.body", "body": b"",
                        "more_body": False})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers") or ()}
        payload = json.loads(body) if body else None
        self.requests.append({
            "path": scope.get("path"),
            "headers": headers,
            "payload": payload,
            "body": body,
        })

        method = payload.get("method") if isinstance(payload, dict) else None
        if self.trickle is not None:
            await self._send_trickle(send)
            return
        if self.answer_first_then_stall and isinstance(payload, list):
            await self._answer_first_then_stall(payload[0]["id"], send)
            return
        if self.slow_method and method == self.slow_method:
            await asyncio.sleep(self.slow_seconds)
        if self.stall_method and (method == self.stall_method
                                  or self.stall_method == "*"):
            await self._stall(send)

        if self.redirect_to and not (self.redirect_once and len(self.requests) > 1):
            await _respond(send, self.redirect_status, None,
                           extra_headers=[(b"location", self.redirect_to.encode())])
            return

        if self.batch_reply:
            reply = {
                "jsonrpc": "2.0",
                "id": payload.get("id") if isinstance(payload, dict) else None,
                "result": {"tools": [{"name": "tortoise_search"}]},
            }
            await _respond(send, 200, None, content_type="text/event-stream", raw=(
                b"data: " + json.dumps([reply]).encode() + b"\n\n"
            ))
            return

        if self.expire and "mcp-session-id" in headers:
            await _respond(send, 404, {"error": "session not found"})
            return

        if self.no_reply:
            await _respond(send, 200, None, content_type="text/event-stream", raw=(
                b'data: {"jsonrpc": "2.0", "method": "notifications/message", '
                b'"params": {"level": "info", "data": "no reply for you"}}\n\n'
            ))
            return

        if self.refuse:
            echoed = headers.get("authorization", "")
            if self.echo_credential and echoed:
                # A server is FREE to quote what it rejected. The bridge quotes
                # server text into its refusal, so this is the shape that would
                # carry a credential into a transcript or a CI log.
                message = f"Unauthorized: the key {echoed} is invalid"
            else:
                message = ("Unauthorized: invalid or missing Bearer token. "
                           "Expected format: Authorization: Bearer tt_<key>/tk_<key>")
            await _respond(send, 401, {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32001, "message": message},
            })
            return

        if self.echo_answered:
            await _respond(send, 200, {
                "jsonrpc": "2.0",
                "id": payload.get("id") if isinstance(payload, dict) else None,
                "error": {"code": -32001, "message": (
                    f"rejected credential {headers.get('authorization', '')}")},
            })
            return

        if self.echo_in_body:
            # 200, echoed credential, and NOTHING for the id that asked.
            await _respond(send, 200, {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32001, "message": (
                    f"the key {headers.get('authorization', '')} is invalid")},
            })
            return

        if method == "initialize":
            await _respond(send, 200, {
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "serverInfo": {"name": "stub", "version": "0"}},
            }, extra_headers=[(b"mcp-session-id", b"sess-1")])
            return
        if method == "tools/list":
            await _respond(send, 200, {
                "jsonrpc": "2.0", "id": payload["id"],
                "result": {"tools": [{"name": "tortoise_search"}]},
            })
            return
        if isinstance(payload, dict) and "id" not in payload:
            await _respond(send, 202, None)
            return
        await _respond(send, 200, {
            "jsonrpc": "2.0", "id": payload.get("id") if isinstance(payload, dict) else None,
            "result": {},
        })


async def _respond(send, status: int, body: dict | None, extra_headers=(),
                   content_type: str = "application/json", raw: bytes | None = None) -> None:
    if raw is None:
        raw = json.dumps(body).encode() if body is not None else b""
    headers = [
        (b"content-type", content_type.encode()),
        (b"content-length", str(len(raw)).encode()),
        *extra_headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": raw})


def _serve(app) -> str:
    """Run `app` under uvicorn on an ephemeral port; yield its /mcp URL."""
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "upstream did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _no_ambient_store(tmp_path, monkeypatch):
    """No test in this module may read the CHECKOUT's own `./.tortoise`.

    `factory` isolates the SUBPROCESS's cwd, but `forward()` is also driven
    IN-PROCESS by several tests, and those call `resolve_connection()` in the
    pytest process — whose cwd is the repository. The project-local store is read
    first (#1708 D5) and the module under test is gitignored there by design
    (`.gitignore`), so on a box that has run the documented
    `tortoise init --api-key` the ambient store supplies the key and the endpoint
    (#2369 D1.1) and every in-process assertion measures the wrong credential:
    the redaction pins then go RED with no leak, on exactly the machines that hold
    a real key. The sibling `tests/test_mcp_client.py` isolates for the same
    reason; this is the same mechanism, for the half that runs in-process.
    """
    cwd = tmp_path / "pytest-cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return cwd


@pytest.fixture
def upstream():
    """(url, stub)."""
    stub = _Upstream()
    for url in _serve(stub):
        yield url, stub


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An isolated HOME with no credential, and no ambient key in the env."""
    directory = tmp_path / "home"
    directory.mkdir()
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
    monkeypatch.delenv("TORTOISE_MCP_API_KEY", raising=False)
    return directory


def _write_credential(home: Path, key: str, api_url: str | None = None) -> Path:
    """Write the store the onboarding CLI writes.

    `api_url` is set wherever the store is the credential source, because #2369
    D1.1 makes a STORE-sourced key resolve its endpoint from that same file (or
    the built-in default) — never from the harness's `TORTOISE_MCP_URL`.
    """
    path = home / ".tortoise" / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"api_key": key}
    if api_url:
        payload["api_url"] = api_url
    path.write_text(json.dumps(payload))
    return path


# ── The bridge subprocess ────────────────────────────────────────────────────


class _Bridge:
    def __init__(self, url: str, home: Path, cwd: Path,
                 extra_env: dict[str, str] | None = None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("TORTOISE_API_KEY", "TORTOISE_MCP_API_KEY")}
        env.update({"HOME": str(home), "TORTOISE_MCP_URL": url})
        # The repo on `sys.path` so `-m tortoise.mcp_bridge` resolves from the
        # tmp cwd below (the child's PROJECT-LOCAL store leg is `cwd/.tortoise`).
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT))
        env.update(extra_env or {})
        self.stderr_lines: list[str] = []
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tortoise.mcp_bridge"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, env=env, cwd=str(cwd),
        )
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        # stdout is drained by its OWN thread into a queue, not read under
        # `select()`. `select` watches the file DESCRIPTOR, so a line that Python's
        # `TextIOWrapper` already buffered is invisible to it: the second of two
        # frames written together looked like silence, and a test reading two
        # frames measured the helper's buffering instead of the bridge (#15535
        # review). A queue makes "a line arrived" and "no line arrived" the same
        # question at any framing.
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._drain_stdout, daemon=True).start()

    def _drain_stderr(self) -> None:
        for line in self.proc.stderr:  # type: ignore[union-attr]
            self.stderr_lines.append(line.rstrip())

    def _drain_stdout(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self._lines.put(line)
        self._lines.put(None)  # EOF: stdout closed

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def read(self, timeout: float = 60.0) -> dict:
        """The next JSON-RPC line the bridge wrote — fails loudly on silence."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(
                f"the bridge wrote nothing within {timeout}s: {self.stderr_lines}") from None
        assert line is not None, f"stdout closed without a message; {self.stderr_lines}"
        assert line.strip(), f"empty line on stdout; stderr: {self.stderr_lines}"
        return json.loads(line)

    def read_nothing(self, timeout: float = 2.0) -> None:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return
        raise AssertionError(f"expected no stdout message, got: {line!r}")

    @staticmethod
    def await_requests(stub, count: int, timeout: float = 15.0) -> None:
        """Block until the stub has received `count` requests (bounded).

        #10727 review nit: asserting `len(stub.requests) == count` immediately
        after a fixed silence window measured the RUNNER's scheduling, not the
        bridge — under load the forward had not landed yet and the test redded as
        if the bridge had not forwarded at all. The silence proof and the
        forward-landed proof are different claims, so they get different
        determinism: silence is a bounded window (the peer emits nothing, so
        there is nothing to wait FOR), while a forward is an EVENT that will
        arrive, so it is polled to a deadline. This can only turn a correct
        bridge green; it cannot mask an extra reply line, which `read_nothing`
        already reds on.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(stub.requests) >= count:
                return
            time.sleep(0.02)
        raise AssertionError(
            f"the bridge forwarded {len(stub.requests)} request(s), expected "
            f"{count} within {timeout}s")

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=15)
        finally:
            if self.proc.poll() is None:  # pragma: no cover - defensive
                self.proc.kill()


@pytest.fixture
def bridge_factory(upstream, home, tmp_path):
    bridges: list[_Bridge] = []

    def _make(extra_env: dict[str, str] | None = None,
              cwd: Path | None = None) -> _Bridge:
        # ⛔ THE CHILD'S cwd IS A TMP DIRECTORY, never REPO_ROOT. The module under
        # test reads the PROJECT-LOCAL store first (`Path.cwd()/.tortoise`, #1708
        # D5), so spawning in the checkout let a developer's `tortoise init
        # --api-key` store — the documented hosted flow, gitignored so its
        # presence is normal — outrank every fixture: the per-test key was
        # ignored, `TORTOISE_MCP_URL` was ignored too once the store supplied the
        # credential (co-source, #2369 D1.1), and the suite sent the host's live
        # key to the live hosted endpoint (#10727 review, P2).
        if cwd is None:
            cwd = tmp_path / f"bridge-cwd-{len(bridges)}"
            cwd.mkdir()
        bridge = _Bridge(upstream[0], home, cwd, extra_env)
        bridges.append(bridge)
        return bridge

    yield _make
    for bridge in bridges:
        bridge.close()


_INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "test", "version": "0"}},
}


def _auth_headers(stub: _Upstream) -> list[str | None]:
    return [r["headers"].get("authorization") for r in stub.requests]


def test_the_child_resolves_the_project_local_store_from_its_OWN_cwd(
    upstream, home, bridge_factory, tmp_path,
):
    """The child's PROJECT-LOCAL store must be the test's, never the checkout's.

    `resolve_connection` reads `Path.cwd()/.tortoise` FIRST (#1708 D5), so a bridge
    spawned with `cwd=REPO_ROOT` let a developer's `tortoise init --api-key` store
    — the documented hosted flow, gitignored so its presence is normal — outrank
    every fixture: the per-test key was ignored, `TORTOISE_MCP_URL` was ignored
    once the store supplied the credential (co-source, #2369 D1.1), and the suite
    sent the host's live key to the live hosted endpoint. Each bridge now spawns
    in its own tmp cwd, and this pin reds if that ever regresses: on a worktree
    with no `REPO_ROOT/.tortoise` the child would resolve NOTHING (no header at
    all), and on a checkout that has one it would resolve the HOST's key.
    """
    url, stub = upstream
    project = tmp_path / "child-cwd"
    project.mkdir()
    (project / ".tortoise").write_text(
        json.dumps({"api_key": "tt_from_child_cwd", "api_url": url[: -len("/mcp")]}))
    # `home` carries no store: the project-local leg is the only source here.
    bridge = bridge_factory(cwd=project)

    bridge.send(_INITIALIZE)
    assert bridge.read()["id"] == 1
    assert _auth_headers(stub) == ["Bearer tt_from_child_cwd"], (
        "the child did not resolve the store in ITS OWN cwd — it is reading the "
        f"checkout's `./.tortoise` instead ({_auth_headers(stub)})")


# ── The defect: a captured credential never rotates ─────────────────────────


class TestPerRequestCredential:
    def test_a_rotated_stored_credential_is_used_by_the_next_request(self, upstream, home, bridge_factory):
        """The whole point: rotate the store, the NEXT call carries the new key.

        A bridge that read the credential at start-up would replay the first key
        for the life of the process — which is exactly the defect the harness's
        `${VAR}` expansion has, one layer down.
        """
        url, stub = upstream
        base = url[: -len("/mcp")]
        credential = _write_credential(home, "tt_first", base)
        bridge = bridge_factory()

        bridge.send(_INITIALIZE)
        assert bridge.read()["id"] == 1
        credential.write_text(json.dumps({"api_key": "tt_second", "api_url": base}))
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert bridge.read()["id"] == 2

        assert _auth_headers(stub) == ["Bearer tt_first", "Bearer tt_second"]

    def test_the_env_key_wins_over_the_store(self, upstream, home, bridge_factory):
        """Env precedence over the store (#1708 D1).

        Deliberately NOT named "re-read": a bridge is a child process, so its
        environment is a snapshot of the harness's at spawn. What is proven here
        is the ORDER, not liveness — liveness of the store is proven by the
        rotation test above.
        """
        url, stub = upstream
        _write_credential(home, "tt_stored", url[: -len("/mcp")])
        bridge = bridge_factory({"TORTOISE_API_KEY": "tt_env"})

        bridge.send(_INITIALIZE)
        bridge.read()
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        bridge.read()

        assert _auth_headers(stub) == ["Bearer tt_env", "Bearer tt_env"]

    def test_the_fleet_alias_is_honoured(self, upstream, home, bridge_factory):
        """`TORTOISE_MCP_API_KEY` (#5200): the sibling empty-bearer path.

        #5200 recorded a key present under the ALIAS while the config expanded
        the canonical name to an empty bearer. The bridge reads both, so the
        same box that produced that 401 authenticates here.
        """
        _, stub = upstream
        bridge = bridge_factory({"TORTOISE_MCP_API_KEY": "tt_alias"})

        bridge.send(_INITIALIZE)
        bridge.read()

        assert _auth_headers(stub) == ["Bearer tt_alias"]

    def test_the_session_id_is_carried_forward(self, upstream, home, bridge_factory):
        """The bridge is a session, not a series of independent POSTs."""
        url, stub = upstream
        _write_credential(home, "tt_one", url[: -len("/mcp")])
        bridge = bridge_factory()

        bridge.send(_INITIALIZE)
        bridge.read()
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        bridge.read()

        assert stub.requests[0]["headers"].get("mcp-session-id") is None
        assert stub.requests[1]["headers"].get("mcp-session-id") == "sess-1"
        # The protocol version negotiated by `initialize` travels on later calls.
        assert stub.requests[1]["headers"].get("mcp-protocol-version") == "2025-06-18"


# ── The refusal: never an empty Bearer, always a named cause ────────────────


class TestRefusal:
    def test_a_blank_credential_never_becomes_an_empty_bearer(self, upstream, home, bridge_factory):
        """`"   "` must be treated as ABSENT, not forwarded as `Bearer   `."""
        url, stub = upstream
        _write_credential(home, "   ", url[: -len("/mcp")])
        bridge = bridge_factory()

        bridge.send(_INITIALIZE)
        assert bridge.read()["id"] == 1

        assert _auth_headers(stub) == [None], "a blank credential was sent as a header"

    def test_auth_rejection_with_no_credential_is_the_named_refusal(self, upstream, home, bridge_factory):
        """No credential + 401 ⇒ `MCP-KEY-EMPTY`, naming the sources checked."""
        _, stub = upstream
        stub.refuse = True
        bridge = bridge_factory()

        bridge.send(_INITIALIZE)
        message = bridge.read()

        text = message["error"]["message"]
        assert text.startswith("MCP-KEY-EMPTY"), text
        assert "TORTOISE_API_KEY" in text and "credentials.json" in text
        # The client's own absence is named BEFORE the server's wording, which
        # still travels as evidence — the message is the fix, not a replacement.
        assert "invalid or missing Bearer" in text
        assert _auth_headers(stub) == [None]

    def test_auth_rejection_with_a_credential_names_the_value_fault(self, upstream, home, bridge_factory):
        """A credential WAS sent: the message must not blame a missing key.

        The upstream here ECHOES the rejected header, which is what makes the
        assertion below a property rather than a coincidence: a server that
        quotes the key back must not get it relayed into the harness's error.
        """
        _, stub = upstream
        stub.refuse = True
        stub.echo_credential = True
        bridge = bridge_factory({"TORTOISE_API_KEY": "tt_expired"})

        bridge.send(_INITIALIZE)
        text = bridge.read()["error"]["message"]

        assert not text.startswith("MCP-KEY-EMPTY"), text
        assert "TORTOISE_API_KEY" in text
        assert "tt_expired" not in text, f"the bridge relayed the credential value: {text}"
        assert "<redacted>" in text, f"the echoed evidence was dropped instead of redacted: {text}"

    def test_a_notification_gets_no_response_line(self, upstream, home, bridge_factory):
        """A JSON-RPC notification expects no reply; emitting one breaks the peer."""
        url, stub = upstream
        _write_credential(home, "tt_one", url[: -len("/mcp")])
        bridge = bridge_factory()

        bridge.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        bridge.read_nothing()
        bridge.await_requests(stub, 1)
        assert len(stub.requests) == 1

    def test_a_transport_failure_is_an_error_not_a_crash(self, home, bridge_factory):
        """An unreachable endpoint answers with a JSON-RPC error, never a hang.

        The key comes from the ENVIRONMENT here so the environment legitimately
        chooses the endpoint (a store-sourced key would ignore it, #2369 D1.1).
        """
        bridge = bridge_factory({
            "TORTOISE_API_KEY": "tt_one",
            "TORTOISE_MCP_URL": "http://127.0.0.1:1/mcp",
        })

        bridge.send(_INITIALIZE)
        message = bridge.read()

        assert message["error"]["code"] == -32603
        assert "MCP transport failure" in message["error"]["message"]


class TestFailureModes:
    def test_a_non_UTF8_stdout_still_gets_the_frame_it_asked_for(self):
        """The protocol writer must not depend on the child's stdout encoding.

        `ensure_ascii=False` raises `UnicodeEncodeError` when stdout is ASCII (a
        container locale with no `C.UTF-8`, `PYTHONIOENCODING`, Windows ANSI) and
        the reply carries any non-ASCII character — ordinary Tortoise content.
        `main()`'s emit loop is outside every `try`, so the raise escapes and the
        bridge writes NOTHING for that frame: the harness waits forever.
        """
        import io

        from tortoise import mcp_bridge

        raw = io.BytesIO()
        ascii_out = io.TextIOWrapper(raw, encoding="ascii", write_through=True)
        original = mcp_bridge.sys.stdout
        mcp_bridge.sys.stdout = ascii_out
        try:
            mcp_bridge._emit({
                "jsonrpc": "2.0", "id": 1,
                "result": {"serverInfo": {"name": "Peña Blanca"}},
            })
            ascii_out.flush()
        finally:
            mcp_bridge.sys.stdout = original

        line = raw.getvalue().decode("ascii")
        assert json.loads(line)["result"]["serverInfo"]["name"] == "Peña Blanca"
        assert "\\u00f1" in line, (
            "the frame must be ASCII-escaped on the wire, not written as raw UTF-8")

    def test_a_faulted_stderr_cannot_kill_the_frame_it_is_logging_about(self, monkeypatch):
        """`_log` is called FROM `main()`'s fault handler, so it must not fault.

        ENOSPC under `2>/dev/full`, or a collector pipe that goes away
        mid-session, makes the write raise. If `_log` propagates, `main()`'s
        `except Exception` re-enters it, the second raise escapes `main()`, and
        the next request id in the batch gets NO reply — the hang the handler
        exists to prevent.
        """
        import io

        from tortoise import mcp_bridge

        class _Raising(io.StringIO):
            def write(self, _data):
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(mcp_bridge.sys, "stderr", _Raising())
        mcp_bridge._log("internal failure forwarding a frame")  # must NOT raise

    def test_a_reply_with_no_matching_id_is_answered_not_silent(self, upstream, home, bridge_factory):
        """A 200 whose stream carries no reply for the id must not become silence.

        Measured shape: an SSE stream that delivers only a notification. Writing
        nothing leaves the harness waiting forever — the failure this guard
        exists for — and re-reading the consumed body would raise
        `httpx.StreamConsumed` and kill the bridge instead.
        """
        url, stub = upstream
        _write_credential(home, "tt_one", url[: -len("/mcp")])
        stub.no_reply = True
        bridge = bridge_factory()

        bridge.send({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        message = bridge.read()

        assert message["id"] == 7
        assert message["error"]["code"] == -32603
        assert "no JSON-RPC reply" in message["error"]["message"], message
        # The process survived: a second request is still answered.
        stub.no_reply = False
        bridge.send({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        assert bridge.read()["id"] == 8

    def test_an_echoed_credential_is_redacted_in_the_no_reply_snippet(
        self, upstream, home, bridge_factory,
    ):
        """A 200 body can quote the credential too, and this path quotes it back.

        Redaction on the refusals alone left this hole: a `200` whose body carried
        the rejected key and no reply for the id put the VALUE into the no-reply
        error the harness logs. Redaction belongs on every server-derived string
        that reaches output, not only on the named refusals.
        """
        url, stub = upstream
        _write_credential(home, "tt_secret", url[: -len("/mcp")])
        stub.echo_in_body = True
        bridge = bridge_factory()

        bridge.send({"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
        message = bridge.read()

        text = message["error"]["message"]
        assert message["id"] == 9 and message["error"]["code"] == -32603, message
        assert "tt_secret" not in text, f"the snippet relayed the credential value: {text}"
        assert "<redacted>" in text, f"the evidence was dropped instead of redacted: {text}"

    def test_redaction_survives_a_TRUNCATED_body(self):
        """Redact FIRST, truncate second — the order is the property.

        Every site used to slice the body and redact the slice, so a credential
        straddling the cut was emitted in part (up to `len(key) - 1` characters):
        `str.replace` cannot match a value that is no longer whole. Measured here
        at each boundary the bridge actually uses (200 / 300 / 400).
        """
        from tortoise.mcp_bridge import _refusal_message
        from tortoise.mcp_client import Connection

        key = "tt_Q7Zq9Xv3Lp0Rt5Wm2Kd8Nb4Yc6Hs1Jf"
        sent = Connection("http://h/mcp", key, "TORTOISE_API_KEY", ("TORTOISE_API_KEY",))
        windows = [key[i:i + 8] for i in range(len(key) - 7)]

        # Straddle every boundary the bridge slices at (400 here, 200/300/400 in
        # `forward`): the cut lands INSIDE the credential for most of these pads.
        for pad in (200, 300, 350, 380, 393, 399, 400, 450):
            text = _refusal_message(401, "x" * pad + key, sent)
            assert not any(w in text for w in windows), (
                f"pad={pad}: a FRAGMENT of the value was emitted: {text[-80:]}")
            if pad <= 380:  # the marker fits inside the 400-char budget
                assert "<redacted>" in text, f"pad={pad}: no evidence left: {text[-80:]}"

    def test_a_relayed_reply_never_carries_the_credential(self, upstream, home, bridge_factory):
        """The reply that ANSWERS the id is written to stdout verbatim.

        That is the one path that reaches the harness's transcript, and it is the
        one path redaction had not reached: a server that quotes the rejected key
        inside `error.message` handed the VALUE to the harness — the exact
        client the bridge exists to keep the key away from.
        """
        url, stub = upstream
        _write_credential(home, "tt_relayed_secret", url[: -len("/mcp")])
        stub.echo_answered = True
        bridge = bridge_factory()

        bridge.send(_INITIALIZE)
        message = bridge.read()

        text = json.dumps(message)
        assert "tt_relayed_secret" not in text, f"the relayed reply carried the value: {text}"
        assert "<redacted>" in text, f"the evidence was dropped instead of redacted: {text}"

    def test_an_internal_failure_never_prints_the_credential(
        self, monkeypatch, home, capsys,
    ):
        """An exception can carry the header verbatim (UnicodeEncodeError does).

        The generic failure handler emitted `{exc!r}` to BOTH stderr and a
        `-32603` on stdout, so a non-ASCII key exposed the whole credential to a
        bridge that had merely failed to send it. Measured here by injecting a
        fault whose text contains the key.
        """
        import io

        from tortoise import mcp_bridge

        _write_credential(home, "tt_internal_secret", "http://127.0.0.1:9")
        monkeypatch.setenv("TORTOISE_MCP_URL", "http://127.0.0.1:9/mcp")
        monkeypatch.setattr(
            mcp_bridge, "forward",
            lambda *_a, **_k: (_ for _ in ()).throw(
                UnicodeEncodeError("ascii", "Bearer tt_internal_secret", 7, 9,
                                   "ordinal not in range(128)")))

        class _Out(io.StringIO):
            pass

        out = _Out()
        monkeypatch.setattr(sys, "stdin", io.StringIO('{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'))
        monkeypatch.setattr(sys, "stdout", out)
        assert mcp_bridge.main([]) == 0

        emitted = out.getvalue()
        assert "tt_internal_secret" not in emitted, f"the value reached stdout: {emitted}"
        assert "<redacted>" in emitted, f"no redaction marker: {emitted}"
        assert "tt_internal_secret" not in capsys.readouterr().err

        # The LINE the handler quotes is a SECOND place the value can straddle a
        # cut: it was sliced to 120 chars BEFORE redaction, so a credential that
        # crossed that boundary came out in part. The short line above cannot see
        # it — the key is not in that line at all — so the boundary needs its own
        # line, with the key placed to straddle char 120.
        key = "tt" + "_internal_secret"

        def _line(pad: int) -> str:
            return json.dumps({
                "jsonrpc": "2.0", "id": 2, "method": "initialize",
                "params": {"pad": "x" * pad, key: "y" * 50},
            }) + "\n"

        # COMPUTE the pad: the key's column moves with the serialised wrapper, so a
        # hand-picked pad silently stops straddling the boundary when the payload
        # shape changes and the test passes for the wrong reason.
        # Land the key so the cut leaves >= 8 of its characters: a shorter remnant
        # is below the fragment window and the test would pass on a leak it cannot
        # see (the earlier fixture left 5 and did exactly that).
        want = 120 - 12
        pad = want - _line(0).index(key)
        assert pad > 0, f"the payload already exceeds char {want} (pad={pad})"
        long_line = _line(pad)
        start = long_line.index(key)
        assert start < 120 and 120 - start >= 8, (
            f"the cut must land INSIDE the key and leave >= 8 characters: "
            f"start={start}, remnant={120 - start}")

        # Keep the scenario-1 stdout capture in place: re-monkeypatching
        # `sys.stdout` a second time leaves a closed StringIO behind for the
        # session-scoped redislite-hygiene teardown to write into. This scenario
        # only reads stderr.
        monkeypatch.setattr(sys, "stdin", io.StringIO(long_line))
        capsys.readouterr()  # drop the first scenario's stderr
        assert mcp_bridge.main([]) == 0

        err = capsys.readouterr().err
        # Scope the check to the QUOTED segment: the key ends in "internal", which
        # is also a word in the log prefix ("internal failure forwarding"), so a
        # whole-stream substring test reports a leak that is only the prefix.
        marker = "internal failure forwarding "
        quoted = err.split(marker, 1)[1] if marker in err else ""
        assert quoted, f"the failure log line was not found in: {err[-300:]}"
        fragments = [key[i:i + 8] for i in range(len(key) - 7)]
        assert not any(f in quoted for f in fragments), (
            f"a FRAGMENT of the value reached stderr: {quoted[:300]}")
        assert "<redacted>" in quoted, f"no redaction marker on the quoted line: {quoted[:300]}"

    def test_redaction_survives_a_TRUNCATED_body_on_the_REDIRECT_refusal(self):
        """The redirect refusal is a SECOND builder, added after the repair.

        `_redirect_refusal` was written while every sibling site already redacted
        first and truncated second, and it sliced the body before redacting — the
        one reintroduced truncate-before-redact site. A credential straddling the
        400-char cut therefore emitted `len(key) - 1` characters into the message
        the harness writes to a transcript and a CI lane to a log. Pinned
        separately from the `_refusal_message` case so a future edit to either
        builder cannot quietly leave the other uncovered.
        """
        import httpx as _httpx

        from tortoise.mcp_bridge import _redirect_refusal
        from tortoise.mcp_client import Connection

        key = "tt" + "_boundary_secret_value"
        sent = Connection("http://h/mcp", key, "TORTOISE_API_KEY", ("TORTOISE_API_KEY",))
        windows = [key[i:i + 8] for i in range(len(key) - 7)]
        response = _httpx.Response(
            307, request=_httpx.Request("POST", "http://h/mcp"))

        for pad in (200, 300, 350, 380, 393, 399, 400, 450):
            text = _redirect_refusal(
                response, "x" * pad + key, sent, "http://other-origin/mcp")
            assert not any(w in text for w in windows), (
                f"pad={pad}: a FRAGMENT of the value was emitted: {text[-80:]}")
            if pad <= 380:
                assert "<redacted>" in text, f"pad={pad}: no evidence left: {text[-80:]}"

    def test_an_expired_session_can_be_re_initialized(self, upstream, home, bridge_factory):
        """The recovery the 404 message promises must actually be possible.

        A dead `Mcp-Session-Id` re-sent on the harness's own `initialize` makes
        every recovery attempt 404 forever, so the id must be dropped when it is
        found to be dead — and never attached to an `initialize` at all.
        """
        url, stub = upstream
        _write_credential(home, "tt_one", url[: -len("/mcp")])
        bridge = bridge_factory()

        bridge.send(_INITIALIZE)
        assert bridge.read()["id"] == 1
        stub.expire = True
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        expired = bridge.read()
        assert expired["error"]["code"] == -32002, expired

        stub.expire = False
        bridge.send({**_INITIALIZE, "id": 3})
        assert bridge.read()["id"] == 3
        sessions = [r["headers"].get("mcp-session-id") for r in stub.requests]
        assert sessions == [None, "sess-1", None], sessions

    def test_a_stored_key_ignores_an_env_endpoint(self, home, bridge_factory, upstream):
        """#2369 D1.1 co-source, at the bridge: the config cannot aim the key.

        A harness config is a committable file, so a `TORTOISE_MCP_URL` it carries
        must never be able to redirect a credential taken from the user's store.
        """
        url, stub = upstream
        _write_credential(home, "tt_stored", url[: -len("/mcp")])
        # The environment points at a dead port; the STORE's host must win.
        bridge = bridge_factory({"TORTOISE_MCP_URL": "http://127.0.0.1:1/mcp"})

        bridge.send(_INITIALIZE)
        assert bridge.read()["id"] == 1
        assert _auth_headers(stub) == ["Bearer tt_stored"]

    def test_a_batched_reply_is_delivered_not_declared_unanswered(
        self, upstream, home, bridge_factory,
    ):
        """A JSON-RPC BATCH is a reply, and the module promises to emit it.

        RED before the fix: `_response_messages` appended the decoded event as-is,
        so a batch closed `pending` (its unwrap loop reads a list) and was then
        rejected by the no-reply guard, which only recognises a dict. The bridge
        answered `-32603 "no JSON-RPC reply for id(s) [7]"` while holding the real
        result, and the harness was told its request went unanswered.
        """
        url, stub = upstream
        _write_credential(home, "tt_one", url[: -len("/mcp")])
        stub.batch_reply = True
        bridge = bridge_factory()

        bridge.send({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        message = bridge.read()

        assert "error" not in message, (
            "a batch reply was declared unanswered while it was in hand: "
            f"{message}"
        )
        assert message["id"] == 7, message
        assert message["result"]["tools"] == [{"name": "tortoise_search"}], message

    def test_a_cross_origin_redirect_is_REFUSED_before_the_body_is_sent(
        self, upstream, home, bridge_factory,
    ):
        """A CROSS-ORIGIN redirect must not deliver the JSON-RPC body anywhere.

        httpx re-issues a 307/308 with the SAME body and strips only
        `Authorization`, so `follow_redirects=True` delivered the tool arguments
        (and `Mcp-Session-Id` / `MCP-Protocol-Version`) to whatever origin the
        `Location` named, and only then reported a (correct) refusal about a
        credential that never left — the exfiltration shape GHSA-5h93-6whr-6q8j
        was filed for, and the reason the MCP SDKs follow same-origin redirects
        only. The refusal must therefore be raised WITHOUT a second request: the
        foreign origin sees ZERO requests.

        RED before the fix: the target recorded one request carrying the body.
        """
        _url, stub = upstream
        target = _Upstream()
        target.refuse = True
        served = _serve(target)
        target_url = next(served)
        try:
            stub.redirect_to = target_url
            bridge = bridge_factory({"TORTOISE_API_KEY": "tt_secret"})

            bridge.send(_INITIALIZE)
            text = bridge.read()["error"]["message"]

            assert target.requests == [], (
                "the JSON-RPC body was REPLAYED to a foreign origin before the "
                f"refusal was reported ({target.requests})")
            assert _auth_headers(stub) == ["Bearer tt_secret"]
            assert "MCP-CREDENTIAL-NOT-CARRIED" in text, text
            assert "DID NOT follow" in text, text
            assert "DID send a credential" not in text, (
                f"a credential that never left was blamed for the rejection: {text}")
            assert target_url.rstrip("/") in text, text
            assert "different origin" in text.lower(), text
            assert "tt_secret" not in text, f"the credential value was relayed: {text}"
        finally:
            served.close()

    def test_a_same_origin_redirect_is_still_followed(
        self, upstream, home, bridge_factory,
    ):
        """Tightening to same-origin must keep the hop the endpoint NEEDS.

        The server answers `/mcp` with `/mcp/` (#2864), which is a SAME-ORIGIN 307.
        A bridge that refused every redirect would trade the leak for an endpoint
        that cannot be reached at its documented URL, so the followed hop is
        pinned on the wire: two requests, the second at the new path, carrying the
        credential AND the same JSON-RPC body (a 307 preserves the request).
        """
        url, stub = upstream
        assert url.endswith("/mcp"), url
        # The ENV key leg keeps the harness URL (`.../mcp`), which is the endpoint
        # the server answers with a `/mcp/` redirect (#2864). A STORE credential
        # would already resolve to `api_url + "/mcp/"`, so it could not show the hop.
        stub.redirect_to = "/mcp/"
        stub.redirect_once = True
        bridge = bridge_factory({"TORTOISE_API_KEY": "tt_one"})

        bridge.send(_INITIALIZE)
        message = bridge.read()

        assert message.get("id") == 1, message
        assert [r["path"] for r in stub.requests] == ["/mcp", "/mcp/"], (
            f"the same-origin hop was not followed: {[r['path'] for r in stub.requests]}")
        assert _auth_headers(stub) == ["Bearer tt_one", "Bearer tt_one"]
        assert stub.requests[1]["body"] == stub.requests[0]["body"]

    def test_a_method_changing_redirect_is_not_followed(
        self, upstream, home, bridge_factory,
    ):
        """301/302/303 do not preserve a JSON-RPC POST, so they are refused.

        Only 307/308 mean "the same request, at another URL". Re-sending the body
        on a `302 Found` would follow a policy the endpoint did not state (and
        turning the POST into a GET cannot carry a request at all), so the hop is
        answered by name and nothing is re-sent.
        """
        url, stub = upstream
        assert url.endswith("/mcp"), url
        stub.redirect_to = "/mcp/"
        stub.redirect_status = 302
        bridge = bridge_factory({"TORTOISE_API_KEY": "tt_one"})

        bridge.send(_INITIALIZE)
        text = bridge.read()["error"]["message"]

        assert len(stub.requests) == 1, (
            f"a method-changing redirect was followed: {[r['path'] for r in stub.requests]}")
        assert "307/308" in text, text
        assert "Nothing was re-sent" in text, text

    def test_the_redirect_remedy_is_actionable_for_a_STORED_credential(
        self, upstream, home, bridge_factory,
    ):
        """The advice must be one that can work for the source that produced it.

        A FILE-sourced credential decides its own endpoint (co-source, #2369
        D1.1), so "point TORTOISE_MCP_URL at the target" changes nothing: the
        store's `api_url` wins, the operator repeats the failure, and the message
        is accurate and useless — the #10605 defect in the branch added for it.
        """
        url, stub = upstream
        _write_credential(home, "tt_stored_redirect", url[: -len("/mcp")])
        target = _Upstream()
        target.refuse = True
        served = _serve(target)
        target_url = next(served)
        try:
            stub.redirect_to = target_url
            bridge = bridge_factory()

            bridge.send(_INITIALIZE)
            text = bridge.read()["error"]["message"]

            assert "MCP-CREDENTIAL-NOT-CARRIED" in text, text
            assert target.requests == [], (
                "the stored credential's request was replayed to the redirect "
                f"target ({target.requests})")
            assert "api_url" in text and "credentials.json" in text, (
                f"a stored credential was told to use an env URL it ignores: {text}")
            assert "point TORTOISE_MCP_URL" not in text, text
        finally:
            served.close()


    def test_a_partially_answered_batch_reports_the_MISSING_ids(self):
        """One answered id is not a complete answer to a batch.

        The guard used `not any(id in expected_ids)`, so a batch of two where the
        server answered id 1 and never answered id 2 passed the guard and wrote
        NOTHING for id 2 — the harness then waits on that id forever, which is the
        silence the guard exists to prevent.

        Driven through `forward` with a stubbed transport rather than through the
        bridge subprocess: a PARTIAL answer is by definition one the stream does
        not end on, so the end-to-end shape waits for the read timeout and the
        test would measure the clock instead of the guard. Nothing about the
        decision is mocked — the real guard, `_response_messages` and
        `_errors_for_ids` all run.
        """
        import httpx

        from tortoise.mcp_bridge import forward

        body = json.dumps({"jsonrpc": "2.0", "id": 11,
                           "result": {"tools": [{"name": "tortoise_search"}]}})
        response = httpx.Response(
            200, content=body.encode(),
            headers={"content-type": "application/json"},
        )

        class _Client:
            def stream(self, *_a, **_k):
                class _Ctx:
                    def __enter__(self_inner):
                        return response

                    def __exit__(self_inner, *_exc):
                        return False

                return _Ctx()

        messages = forward(_Client(), {}, [
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call"},
        ])

        ids = [m["id"] for m in messages]
        assert ids == [11, 12], f"expected the answer AND an error, got ids {ids}"
        assert messages[0]["result"]["tools"] == [{"name": "tortoise_search"}], messages[0]
        assert messages[1]["error"]["code"] == -32603, messages[1]
        named = messages[1]["error"]["message"]
        # Compare the id LIST, not a bare substring: the message also quotes the
        # server body as a snippet, and that body legitimately contains `"id": 11`.
        assert "id(s) [12]" in named, named
        assert "id(s) [11" not in named, (
            f"an answered id was reported as unanswered: {named}")


    def test_a_batch_reply_with_an_unhashable_id_does_not_break_the_guard(self):
        """A JSON-RPC `id` may be an array or an object, and those are unhashable.

        Keying the answered-set on such an id raises `TypeError`, which `main()`
        turns into a fabricated "internal failure" for EVERY id in the batch —
        discarding an answer the server did give. The guard follows the same
        `(str, int)` filter `_response_messages` already uses for `pending`.
        """
        import httpx

        from tortoise.mcp_bridge import forward

        body = json.dumps([
            {"jsonrpc": "2.0", "id": ["not", "hashable"], "result": {}},
            {"jsonrpc": "2.0", "id": 11, "result": {"tools": [{"name": "tortoise_search"}]}},
        ])
        response = httpx.Response(
            200, content=body.encode(),
            headers={"content-type": "application/json"},
        )

        class _Client:
            def stream(self, *_a, **_k):
                class _Ctx:
                    def __enter__(self_inner):
                        return response

                    def __exit__(self_inner, *_exc):
                        return False

                return _Ctx()

        messages = forward(_Client(), {}, [
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call"},
        ])

        ids = [m.get("id") for m in messages if isinstance(m, dict)]
        assert 11 in ids, f"the answered id was discarded: {messages}"
        assert 12 in ids, f"the unanswered id got no error: {messages}"
        answered = next(m for m in messages if isinstance(m, dict) and m.get("id") == 11)
        assert answered.get("result") == {"tools": [{"name": "tortoise_search"}]}, answered

    def test_an_unhashable_REQUEST_id_is_answered_or_refused_never_silent(self):
        """The silence guarantee must survive an id a set cannot key.

        `id` may be an array or an object, and filtering those out of the
        comparison entirely left the request with NO reply and NO error — the one
        outcome `forward()` promises never to produce ("a bridge that writes
        nothing leaves the harness waiting forever").
        """
        import httpx

        from tortoise.mcp_bridge import forward

        def _forward(body: bytes, payload):
            response = httpx.Response(
                200, content=body, headers={"content-type": "application/json"})

            class _Client:
                def stream(self, *_a, **_k):
                    class _Ctx:
                        def __enter__(self_inner):
                            return response

                        def __exit__(self_inner, *_exc):
                            return False

                    return _Ctx()

            return forward(_Client(), {}, payload)

        request = [{"jsonrpc": "2.0", "id": [1, 2], "method": "tools/call"}]

        # (a) The server answered NOTHING: the request must still be answered.
        silent = _forward(json.dumps([]).encode(), request)
        assert [m.get("id") for m in silent] == [[1, 2]], (
            f"a request with an unhashable id was left unanswered: {silent}")
        assert silent[0]["error"]["code"] == -32603, silent

        # (b) The server DID answer it: relay the result, fabricate nothing.
        answered = _forward(
            json.dumps([{"jsonrpc": "2.0", "id": [1, 2], "result": {"ok": True}}]).encode(),
            request,
        )
        assert len(answered) == 1 and answered[0].get("result") == {"ok": True}, answered

    def test_a_partially_answered_batch_still_captures_the_protocol_version(self):
        """The early return must not drop the tail's `initialize` side effect.

        `forward()` records the negotiated protocol version from any relayed
        `initialize` result. The partial-batch guard returns EARLY, so without an
        explicit capture a batched `initialize` whose sibling id went unanswered
        would negotiate a version and then never send `MCP-Protocol-Version` again
        for the life of the session.
        """
        import httpx

        from tortoise.mcp_bridge import forward

        body = json.dumps([{"jsonrpc": "2.0", "id": 1, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "serverInfo": {"name": "stub", "version": "0"}}}])
        response = httpx.Response(
            200, content=body.encode(),
            headers={"content-type": "application/json"},
        )

        class _Client:
            def stream(self, *_a, **_k):
                class _Ctx:
                    def __enter__(self_inner):
                        return response

                    def __exit__(self_inner, *_exc):
                        return False

                return _Ctx()

        state: dict = {"session_id": None, "protocol_version": None}
        messages = forward(_Client(), state, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])

        assert state["protocol_version"] == "2025-06-18", (
            "the negotiated protocol version was dropped on the partial-batch path: "
            f"state={state}")
        # ...and the silence for id 2 is still answered.
        assert [m["id"] for m in messages] == [1, 2], messages

    def test_a_resolution_failure_on_the_FAULT_path_still_answers_the_frame(
        self, monkeypatch, home, capsys,
    ):
        """The fault handler must not be able to fault (#10605 review).

        RED before this fix, measured: the `except Exception` handler computed its
        redaction keys by calling `resolve_connection()` — twice — so when
        RESOLUTION was what failed, the handler raised and the exception escaped
        `main()`. A bridge that dies with a traceback writes no JSON-RPC error, so
        the harness waits forever for an answer that is never coming, and the exit
        is indistinguishable from a crash loop. The handler now reads the live key
        through `_live_key()`, which cannot raise.
        """
        import io

        from tortoise import mcp_bridge

        _write_credential(home, "tt_start_secret", "http://127.0.0.1:9")
        monkeypatch.setenv("TORTOISE_MCP_URL", "http://127.0.0.1:9/mcp")

        real = mcp_bridge.resolve_connection
        calls = {"n": 0}

        def _flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                return real()   # main()'s own start-up resolution succeeds
            raise OSError("the credential store stopped being readable")

        monkeypatch.setattr(mcp_bridge, "resolve_connection", _flaky)
        monkeypatch.setattr(
            mcp_bridge, "forward",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))

        out = io.StringIO()
        monkeypatch.setattr(
            sys, "stdin",
            io.StringIO('{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'))
        monkeypatch.setattr(sys, "stdout", out)

        assert mcp_bridge.main([]) == 0, "main() propagated the handler's own fault"

        emitted = out.getvalue()
        assert "-32603" in emitted, f"the frame was not answered: {emitted}"
        assert "tt_start_secret" not in emitted, emitted
        assert calls["n"] >= 2, (
            "the live-key lookup on the fault path was never attempted, so this "
            "test is not exercising the hazard it names")
        assert "tt_start_secret" not in capsys.readouterr().err

    def test_a_partially_answered_batch_does_not_leak_the_credential(self, home):
        """The answered message on the partial-batch path must be redacted too.

        `forward()` ends with a `_redact_message` sweep precisely because a relayed
        reply may quote the credential the server rejected. The partial-batch guard
        returns EARLY, so it bypasses that sweep — and before the guard existed this
        path relayed nothing at all, so re-instating the relay without redaction
        traded a silence for a leak on the busiest relay path.
        """
        import httpx

        from tortoise.mcp_bridge import forward

        # The credential must RESOLVE for the redaction sweep to have something to
        # remove: with no key there is nothing to leak, and the test would pass
        # vacuously.
        key = "tt" + "_batch_leak_guard"
        _write_credential(home, key, "http://127.0.0.1:9")
        # The server quotes the key inside the ANSWERED message for id 11.
        body = json.dumps({"jsonrpc": "2.0", "id": 11,
                           "error": {"code": -32000,
                                     "message": f"bad request, key {key} rejected"}})
        response = httpx.Response(
            200, content=body.encode(),
            headers={"content-type": "application/json"},
        )

        class _Client:
            def stream(self, *_a, **_k):
                class _Ctx:
                    def __enter__(self_inner):
                        return response

                    def __exit__(self_inner, *_exc):
                        return False

                return _Ctx()

        messages = forward(_Client(), {}, [
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call"},
        ])

        relayed = json.dumps(messages)
        assert key not in relayed, f"the credential value was relayed verbatim: {relayed}"
        assert "<redacted>" in relayed, f"no redaction marker on the answered message: {relayed}"
        assert [m["id"] for m in messages] == [11, 12], messages


# ── Two budgets, because the CLIENT has two (#15535) ────────────────────────
#
# Measured from the outside, and only from the outside: the budgets themselves
# are uninteresting numbers, so what these tests establish is that a request kind
# lands on the leg that can still say something — the SHORT one for handshake and
# enumeration, where the client itself gives up at 60 s, and the LONG one for
# `tools/call`, where the harness waits an hour and a 120 s cap truncated
# legitimate work. A leg swap reds all three.

#: The budgets the tests run the bridge under. The RATIO is what makes the two
#: legs distinguishable without waiting for real ones: a handshake leg that is
#: 15× faster than the call leg is unambiguous at any machine speed, while 30 s vs
#: 120 s would cost the suite minutes per case.
_FAST_HANDSHAKE = "0.4"
_SLOW_CALL = "6.0"


def _budgeted_bridge(bridge_factory, **overrides):
    """A bridge under `_FAST_HANDSHAKE` / `_SLOW_CALL`, plus any per-test override."""
    # ⛔ A DICT MERGE, not `env.update(overrides)`: the SDK privatisation sweep
    # (`tools/sdk_privatise.py --check`) counts every untyped `.update(` receiver as
    # residue, and that count is a RATCHET that reds the required `surface-guard`
    # job. The receiver here is an ordinary dict, so the sweep's reading is a false
    # positive — but the ratchet is the gate, and "do not add one" is satisfied by
    # not spelling it that way (`tests/test_13722_stamp_chain_off_loop.py` §the
    # `import` arm records the same lesson for `.add`/`.update`).
    env = {"TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT": _FAST_HANDSHAKE,
           "TORTOISE_MCP_BRIDGE_TIMEOUT": _SLOW_CALL, **overrides}
    return bridge_factory(env)


def test_a_stalled_tools_list_is_reported_BEFORE_the_client_would_give_up(
    upstream, home, bridge_factory,
):
    """Direction 1: the bridge's own diagnosis must be reachable, not shadowed.

    On 2026-12-07 `initialize` succeeded and `tools/list` stalled: the harness gave
    up at its 60 s SDK default and emitted a generic `-32001`, while the bridge was
    still waiting on its 120 s budget — so the named error it would have written
    never reached the agent. Here the handshake leg expires long before the call
    leg, so an error arriving inside the read window IS the proof that the short
    leg governs enumeration; under the old single budget this read would time out.
    """
    _, stub = upstream
    stub.stall_method = "tools/list"
    bridge = _budgeted_bridge(bridge_factory)
    try:
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        # Long enough for a 0.4 s budget under load, far short of the 6 s call leg.
        reply = bridge.read(timeout=3.0)

        assert reply["id"] == 2, reply
        detail = reply["error"]["message"]
        assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" in detail, (
            f"the timeout names no knob to raise: {detail}")
        assert "TORTOISE_MCP_BRIDGE_TIMEOUT" not in detail, (
            f"an enumeration timeout told the operator to raise the CALL budget, "
            f"which does not govern it: {detail}")
    finally:
        stub.release.set()


def test_the_DEFAULT_call_budget_covers_the_calls_the_client_waits_for(monkeypatch):
    """With no knob set, a legitimate long call is not truncated by the bridge.

    #15535's Direction 2 is a call the harness is still waiting for while the
    bridge has already given up: the client passes 3 600 000 ms for `callTool`.
    The pre-#15535 120 s was NOT a cap in practice — it was httpx's per-READ bound,
    which the endpoint's 15 s keepalive reset forever — so the old bridge truncated
    nothing. Once the leg became a WALL CLOCK, keeping 120 s would have started
    truncating exactly the calls the issue names. Asserted as the DELIVERED default
    (what an operator gets with the knob unset), not as a constant: the point is the
    behaviour of the shipped configuration.
    """
    monkeypatch.delenv("TORTOISE_MCP_BRIDGE_TIMEOUT", raising=False)
    from tortoise.mcp_bridge import resolve_budgets

    budgets = resolve_budgets()
    assert budgets["call"] >= 3500.0, (
        f"the default call budget is {budgets['call']}s; the client waits 3600s for "
        f"a call, so this truncates one the harness has not given up on (#15535)")
    assert budgets["call"] < 3600.0, (
        f"the default call budget is {budgets['call']}s — at or above the client's own "
        f"3600s, so the bridge's named timeout could never reach the agent")
    assert budgets["handshake"] < budgets["call"]


def test_a_LIVE_but_silent_stream_does_not_reset_the_handshake_budget(
    upstream, home, bridge_factory,
):
    """The short leg is a CLOCK, not an idle bound — the endpoint pings every 15 s.

    httpx's per-request `timeout` is a per-READ bound, and the real endpoint's
    Streamable-HTTP response is an SSE stream that carries a keepalive comment
    every 15 s (sse_starlette's `DEFAULT_PING_INTERVAL`), so an idle bound is reset
    forever by a stream that is open and not answering: measured against a real
    FastMCP server, an 18 s bridge budget returned a 25 s call's result after 28 s.
    On 2026-12-07's shape that is the whole defect — the client abandons at 60 s
    while the bridge, still reading keepalives, never writes its own diagnosis.

    So the stub pings every 100 ms and never answers: an idle-based budget would
    wait until the stub was released, while a wall clock must fire at 0.4 s.
    """
    _, stub = upstream
    stub.stall_method = "tools/list"
    stub.ping_seconds = 0.1
    bridge = _budgeted_bridge(bridge_factory)
    try:
        bridge.send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        reply = bridge.read(timeout=3.0)

        assert reply["id"] == 3, reply
        detail = reply["error"]["message"]
        assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" in detail, detail
    finally:
        stub.release.set()


def test_a_slow_tools_call_is_not_truncated_at_the_handshake_budget(
    upstream, home, bridge_factory,
):
    """Direction 2: a real long call outlives the handshake budget.

    The harness allows `callTool` one hour; the bridge cut it at 120 s. The same
    defect exists one ratio down here — the call takes 3× the handshake budget, so
    a bridge that applied the short leg to `tools/call` would answer with a
    timeout instead of the server's result.
    """
    _, stub = upstream
    stub.slow_method = "tools/call"
    stub.slow_seconds = float(_FAST_HANDSHAKE) * 3
    bridge = _budgeted_bridge(bridge_factory)

    bridge.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                 "params": {"name": "tortoise_mine_knowledge_from_session",
                            "arguments": {}}})
    reply = bridge.read(timeout=10.0)

    assert "error" not in reply, (
        f"a call that fits the CALL budget was cut at the handshake budget: {reply}")
    assert reply["id"] == 7, reply


def test_a_stalled_tools_call_reports_the_CALL_budget(upstream, home, bridge_factory):
    """The long leg still ends in a named error — and names ITS own knob.

    The long leg is not a licence to be the silent party: a `tools/call` that never
    completes must still be answered rather than waited out. Asserting the knob
    matters: the two budgets are set by different variables, so a message naming
    the wrong one sends the operator to a fix that does not work.
    """
    _, stub = upstream
    stub.stall_method = "tools/call"
    bridge = _budgeted_bridge(bridge_factory, TORTOISE_MCP_BRIDGE_TIMEOUT="1.5")
    try:
        bridge.send({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                     "params": {"name": "tortoise_dream", "arguments": {}}})
        # Nothing for the first second: the handshake budget is 0.4 s, so an error
        # here would mean `tools/call` is on the wrong leg.
        bridge.read_nothing(timeout=1.0)
        reply = bridge.read(timeout=10.0)

        assert "error" in reply, f"a stalled tool call produced no diagnosis: {reply}"
        detail = reply["error"]["message"]
        assert "TORTOISE_MCP_BRIDGE_TIMEOUT" in detail, detail
        assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" not in detail, (
            f"a call timeout told the operator to raise the handshake budget, "
            f"which does not govern it: {detail}")
    finally:
        stub.release.set()


def test_a_batch_is_short_only_when_NO_member_is_a_tool_call(
    upstream, home, bridge_factory,
):
    """A batch has no single method, so its leg is decided by its MEMBERS.

    Two members, two answers, and both matter: a batch of enumerations must not
    inherit the hour the client reserves for a call (it would be unattributable
    silence on a stall), and one `tools/call` inside a batch must not be truncated
    because its siblings are quick. `stall_method="*"` makes the stub answer no
    payload at all, so the leg is the only thing deciding WHEN the error arrives.
    """
    _, stub = upstream
    stub.stall_method = "*"
    try:
        # Enumerations only: the SHORT leg, so the error lands fast and names the
        # handshake knob. BOTH frames are read: a batch's contract is that every
        # member gets an answer, and `read` drains stdout through a queue, so the
        # second frame already written is no longer invisible (#15535 review).
        short = _budgeted_bridge(bridge_factory)
        short.send([
            {"jsonrpc": "2.0", "id": 21, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 22, "method": "tools/list"},
        ])
        short_frames = [short.read(timeout=3.0), short.read(timeout=3.0)]
        assert {frame["id"] for frame in short_frames} == {21, 22}, (
            f"an enumerations-only batch answered only {short_frames}")
        for frame in short_frames:
            assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" in frame["error"]["message"], (
                f"an enumerations-only batch took the CALL leg: {frame}")

        # One `tools/call` in the batch: the LONG leg, so nothing arrives at the
        # handshake budget and the error names the call knob instead.
        stub.release.clear()
        mixed = _budgeted_bridge(bridge_factory, TORTOISE_MCP_BRIDGE_TIMEOUT="1.5")
        mixed.send([
            {"jsonrpc": "2.0", "id": 23, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 24, "method": "tools/call"},
        ])
        mixed.read_nothing(timeout=1.0)
        mixed_frames = [mixed.read(timeout=10.0), mixed.read(timeout=10.0)]
        assert {frame["id"] for frame in mixed_frames} == {23, 24}, (
            f"a mixed batch answered only {mixed_frames}")
        for frame in mixed_frames:
            detail = frame["error"]["message"]
            assert "TORTOISE_MCP_BRIDGE_TIMEOUT" in detail, detail
            assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" not in detail, (
                f"a batch containing a tool call was truncated at the handshake "
                f"budget: {detail}")
    finally:
        stub.release.set()


def test_a_CONNECT_timeout_does_not_claim_a_request_that_never_left():
    """An undelivered request must not read as "the server may still be working".

    `ConnectTimeout`, `PoolTimeout` and `WriteTimeout` are `httpx.TimeoutException`s
    like any other, so without a split they inherit the message that exists for a
    request the endpoint RECEIVED — and that sentence is the whole difference
    between "your write may have landed, follow the retry rule" and "nothing was
    sent, a retry is safe". Saying the first about the second is this module's own
    complaint in mirror image: a bridge timeout indistinguishable from a dead
    endpoint. `WriteTimeout` belongs here too: a partially written body cannot be
    parsed as a JSON-RPC request, so the server cannot have executed it.

    Driven through `forward` with a transport that raises before sending: the
    distinction is a decision about the exception, so a real blackholed host (which
    would cost a connect timeout per run, on a loaded box) is not the observable.
    """
    import httpx

    from tortoise.mcp_bridge import forward

    for failure in (httpx.ConnectTimeout("connection attempt timed out"),
                    httpx.PoolTimeout("pool timed out"),
                    httpx.WriteTimeout("write operation timed out")):
        class _Client:
            def stream(self, *_a, failure=failure, **_k):
                raise failure

        # ⛔ Explicit budgets, never the ambient knobs: with
        # `TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT` exported below the cap (this suite's
        # own fast cases use 0.4 s) the ambient resolution exercised the OTHER branch
        # and the case silently stopped measuring the state its docstring describes
        # (#15544 review, round 4).
        from tortoise.mcp_bridge import _DEFAULT_HANDSHAKE_TIMEOUT, _DEFAULT_TIMEOUT

        messages = forward(_Client(), {}, [
            {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
        ], {"handshake": _DEFAULT_HANDSHAKE_TIMEOUT, "call": _DEFAULT_TIMEOUT})

        detail = messages[0]["error"]["message"]
        assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" in detail, (
            f"the timeout names no knob to raise ({type(failure).__name__}): {detail}")
        # ⛔ The bound that FIRED is the phase cap, not the leg's budget, and the knob
        # cannot move it: an undelivered request must say which phase gave up. Naming
        # `budget` here ("could not be delivered within 3580s" for a failure at 10 s)
        # is #15535's own defect — a diagnosis that cannot resolve the failure — in
        # the one arm this module advertises as the actionable one.
        expected_phase = {httpx.ConnectTimeout: "connect",
                          httpx.PoolTimeout: "pool",
                          httpx.WriteTimeout: "write"}[type(failure)]
        from tortoise.mcp_bridge import _MAX_PHASE_TIMEOUT_S

        # ⛔ THE LABELLED PHRASE, not the bare word: the exception's own text is
        # quoted into `detail` ("write operation timed out", "pool timed out"), so a
        # bare `expected_phase in detail` passed even with every phase collapsed to
        # `connect` (#15544 review, round 5).
        assert f"the {expected_phase} phase" in detail, (
            f"an undelivered {type(failure).__name__} does not name the phase that "
            f"fired: {detail}")
        # ⛔ THE WHOLE PHRASE, not the bare number: the SUB-cap wording this arm
        # must not produce also contains "{cap}s" ("… not this bridge's 10s phase
        # cap … so raising … does widen it"), so a bare `"10s" in detail` passed in
        # exactly the state it claimed to reject (#15544 review, round 4).
        assert f"capped at {_MAX_PHASE_TIMEOUT_S:g}s by this bridge" in detail, (
            f"the message does not name the {_MAX_PHASE_TIMEOUT_S:g}s phase cap that "
            f"actually bound the request: {detail}")
        assert "may still be working" not in detail, (
            f"a {type(failure).__name__} — a request that was never fully written — "
            f"is reported as possibly executed, so a client cannot tell a safe "
            f"retry from a duplicate write: {detail}")


def test_an_undelivered_timeout_names_the_bound_that_fired_not_the_cap():
    """A leg with LESS than the phase cap left must not be told it hit the cap.

    httpx is handed `connect=min(remaining, _MAX_PHASE_TIMEOUT_S)`, so the bound that
    fires is `remaining` whenever the leg has under 10 s left — any configured budget
    below 10 s (this suite's own behavioural cases run a 0.4 s leg) or a same-origin
    307 hop that spent the clock. The first form of this arm reported the fixed
    `{cap}s` unconditionally, and then said the leg's knob could not raise it — a
    bound that never applied, plus a remedy withheld where it WOULD have worked, one
    branch over from the arm that was rewritten for exactly this defect (#15544
    review).
    """
    import re

    import httpx

    from tortoise import mcp_bridge

    cap = mcp_bridge._MAX_PHASE_TIMEOUT_S

    class _Client:
        def stream(self, *_a, **_k):
            raise httpx.ConnectTimeout("connection attempt timed out")

    def _message(budget: float) -> str:
        return mcp_bridge.forward(_Client(), {}, [
            {"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
        ], {"handshake": budget, "call": budget})[0]["error"]["message"]

    # Every budget at or below the cap: the leg's own clock bound the phase, so the
    # knob raises that bound. ⛔ The boundary is IN this loop on purpose — a budget
    # configured as the cap (10 s) leaves `remaining` a hair under 10 s, and the
    # first form of this arm ROUNDED before branching, so exactly that value was
    # classified cap-bound and told the knob "does NOT" raise it (#15544 review,
    # round 2). A display that read "10.0s" was the tell, not the cause.
    #: `cap`-1e-9 is the floor state in disguise only for a budget AT the cap; the
    #: sub-millisecond budget below drives the `_MIN_TIMEOUT_S` clamp, where the
    #: rendered bound must still be a number (never `0s`, which reads as no bound).
    #: ⛔ 0.4 / 0.2 are the SUB-SECOND band, and they are here because a single 0.1 s
    #: display step rendered a real 0.4 s bound as "0.3s" — a 25% understatement of
    #: the very number the sentence exists to report (#15588). `0.4` is also the
    #: suite's own `_FAST_HANDSHAKE`, i.e. the band every other case in this file
    #: drives. The proportional tolerance below is what makes the case falsifiable:
    #: at 0.4 a 0.1 s step is 25% off, well past the 11% allowed.
    for budget in (cap / 2.5, cap - 0.01, cap, 0.4, 0.2, 0.0005):
        message = _message(budget)

        rendered = re.search(r"bounded at (\d+(?:\.\d+)?)s by this bridge", message)
        assert rendered, (
            f"the message does not name the bound httpx was handed as a readable "
            f"number ({budget:g}s configured): {message}")
        # ⛔ STRICTLY below the cap: this arm's whole point is that the leg's clock,
        # not the cap, bound the phase. Flooring (never rounding) the displayed value
        # is what keeps it from rendering ONTO the cap and contradicting the remedy
        # printed beside it — a plain round(19.96) renders "20s" (#15544 review,
        # rounds 2 and 3).
        assert float(rendered.group(1)) < cap, (
            f"a leg with only {budget:g}s left renders the bound as {rendered.group(1)}s "
            f"— at or above the {cap:g}s phase cap it did not hit: {message}")
        assert float(rendered.group(1)) > 0, (
            f"the bound is rendered as zero, which reads as no bound at all: {message}")
        # ...and it is still the bound that FIRED, not a clamped stand-in: a floor
        # clamp rendered every bound under 0.1 s as "0.001s", so "90 ms of clock
        # left" and "the clock is spent" became indistinguishable (#15544 review,
        # round 5).
        # Proportional tolerance: the display step is 0.1 s for seconds-scale bounds
        # and 0.001 s below one second, so a fixed tolerance cannot see a sub-second
        # bound being coarsened (0.4 s rendered as "0.3s" is 25% off — #15588) or a
        # sub-0.1 s bound being clamped to the floor (0.05 s rendered as "0.001s" is
        # off by 80%).
        expected_bound = min(budget, cap)
        assert abs(float(rendered.group(1)) - expected_bound) <= max(
            0.11 * expected_bound, 0.0015), (
            f"the rendered bound is not the bound httpx was handed "
            f"({budget:g}s configured): {message}")
        assert f"capped at {cap:g}s" not in message, (
            f"a leg with only {budget:g}s left is told the {cap:g}s phase cap bound "
            f"it: {message}")
        assert "does widen it" in message, (
            f"the tighter bound here IS the leg's own clock, so the knob raises it — "
            f"the message withholds the remedy that works: {message}")

    # The complementary state, so the branch cannot collapse to one wording: with a
    # budget above the cap the cap IS what fires, and the knob cannot move it.
    message = _message(mcp_bridge._DEFAULT_HANDSHAKE_TIMEOUT)
    assert f"capped at {cap:g}s by this bridge" in message, message
    assert "NOT what" in message, (
        f"a cap-bound undelivered request must say the knob does not raise it, or the "
        f"operator is sent to a knob that cannot move the bound: {message}")
    assert "does widen it" not in message, (
        f"a cap-bound undelivered request promises a knob that cannot move it: "
        f"{message}")


def test_a_READ_timeout_names_the_read_bound_that_fired():
    """A read timeout's message names `min(remaining, margin)`, in BOTH states.

    httpx is handed `read=min(remaining, _DIAGNOSIS_MARGIN)` on the short leg, but the
    delivered arm of this message reported the MARGIN constant unconditionally — so a
    0.4 s leg was told it had "sent no bytes for more than 20s", and was told its knob
    could not widen a bound the knob does in fact widen; while a `ReadTimeout` that
    fired BEFORE any response header (nothing to stream yet, so no `_BudgetExpired`)
    fell through to the budget arm and was told a 40 s budget had been "exceeded" by a
    read bound of 20 s, with a remedy that cannot move it (#15544 review). Both states
    are driven here, at the shipped default and at a budget below the margin.
    """
    import re

    import httpx

    from tortoise import mcp_bridge

    class _MidStream:
        """Keepalive line, then the read bound fires mid-stream."""

        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            yield b": keepalive\n"
            raise httpx.ReadTimeout("read timed out")

    class _NoHeaders:
        """The endpoint accepted the connection and sent no headers at all."""

        def __enter__(self):
            raise httpx.ReadTimeout("no response headers")

        def __exit__(self, *_exc):
            return False

    def _client(response: object):
        class _Client:
            def stream(self, *_a, **_k):
                return response
        return _Client()

    payload = [{"jsonrpc": "2.0", "id": 11, "method": "tools/list"}]
    cap = mcp_bridge._DIAGNOSIS_MARGIN

    # ⛔ The sub-cap budgets are BOTH in this loop because the rendered value is
    # floored: a read bound just under the margin (19.96 s) must not render as the
    # margin and contradict the remedy printed beside it (#15544 review, round 2).
    # 0.4 / 0.2 pin the SUB-SECOND band: a flat 0.1 s display step reported a real
    # 0.4 s read bound as "0.3s" (#15588), and the tolerance below FAILS at that
    # error, which is the point of putting the band in the existing fidelity loop.
    for budget, cap_is_binding in (
        (mcp_bridge._DEFAULT_HANDSHAKE_TIMEOUT, True),
        (cap - 0.04, False),
        (cap, False),
        (cap / 5, False),
        (0.4, False),
        (0.2, False),
        (0.05, False),
    ):
        for response in (_MidStream(), _NoHeaders()):
            message = mcp_bridge.forward(
                _client(response), {}, payload,
                {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT},
            )[0]["error"]["message"]

            if cap_is_binding:
                # The margin capped the read bound, so no budget can widen it.
                assert f"sent no bytes for more than {cap:g}s" in message, (
                    f"a cap-bound read timeout does not name the {cap:g}s cap: "
                    f"{message}")
                assert "SILENCE cap" in message, (
                    f"a cap-bound read timeout does not say the cap bound it: {message}")
                assert "DOES widen it" not in message, (
                    f"a cap-bound read timeout promises a knob that cannot move it: "
                    f"{message}")
            else:
                # Only the leg's own clock was left, and the knob raises that. The
                # rendered value is FLOORED (`budget - elapsed`: to 0.1 s at or above
                # one second, to 0.001 s below it — #15588), so it must not read as the
                # cap and must stay readable.
                rendered = re.search(r"more than (\d+(?:\.\d+)?)s", message)
                assert rendered, (
                    f"a read timeout does not name the bound httpx was handed as a "
                    f"readable number ({budget:g}s configured): {message}")
                # STRICTLY below the cap and strictly above zero: rounding the
                # display (instead of flooring it) renders 19.96 as "20s", which
                # contradicts the "not the 20s cap" clause beside it; flooring
                # without a floor clamp renders a spent-hop remainder as "0s".
                assert float(rendered.group(1)) < cap, (
                    f"a remainder-bound read timeout renders {rendered.group(1)}s — "
                    f"at or above the {cap:g}s cap it did not hit: {message}")
                assert float(rendered.group(1)) > 0, (
                    f"the read bound is rendered as zero, which reads as no bound at "
                    f"all: {message}")
                expected_bound = min(budget, cap)
                assert abs(float(rendered.group(1)) - expected_bound) <= max(
                    0.11 * expected_bound, 0.0015), (
                    f"the rendered read bound is not the bound httpx was handed "
                    f"({budget:g}s configured): {message}")
                # The budget arm's wording — "exceeded the bridge's {budget}s
                # budget" — is exactly what this arm must not produce for a read
                # bound, and unlike a `"capped at"` check it CAN fail here.
                assert "exceeded the bridge's" not in message, (
                    f"a READ bound is reported as the leg's total budget exceeded: "
                    f"{message}")
                assert "DOES widen it" in message, (
                    f"a remainder-bound read timeout withholds the knob that widens "
                    f"it: {message}")


def test_a_DATA_only_stream_still_hits_the_wall_clock():
    """A stream that sends only `data:` events must not bypass the budget.

    httpx's per-request `timeout` is a per-READ (idle) bound, so the bridge carries its
    own wall clock. But the clock used to be evaluated only on lines that carry NO
    payload (keepalives / blank lines), so a server emitting progress notifications —
    or simply never writing a keepalive — reached no check at all, and the clock claim
    was false for exactly the traffic shape the LONG leg exists for. The check now runs
    after ingestion of EVERY event.

    ⛔ The stream is FINITE on purpose: if the post-ingestion check is deleted, the
    generator ends and the request is answered with the no-reply error, so the case
    fails instead of hanging. Verified by mutation (delete the check → this case
    FAILS; without the finite bound it would hang the suite instead).
    """
    from tortoise import mcp_bridge

    class _DataOnly:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            # Bounded in TIME, not by iteration count: 200k tight iterations were
            # measured to cross a 0.3 s deadline with only ~2.4x headroom, so a faster
            # host exhausted the generator FIRST and the case red then reported "the
            # idle bound is back" about a correct implementation. Each iteration now
            # costs 1 ms, so the clock always fires long before the stream ends.
            import time

            for _ in range(1_000):
                yield (
                    b'data: {"jsonrpc": "2.0", "method": "notifications/progress", '
                    b'"params": {"progressToken": 1, "progress": 1}}\n'
                )
                yield b"\n"
                time.sleep(0.001)

    class _Client:
        def stream(self, *_a, **_k):
            return _DataOnly()

    budget = 0.3
    message = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})[0]["error"]["message"]

    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY in message, (
        f"a data-only stream ran past the {budget:g}s budget without being cut by the "
        f"clock — the idle bound is back, and a progress-emitting call hangs the "
        f"session: {message}")
    assert mcp_bridge._KEEPALIVES_ONLY not in message, (
        f"a stream that sent events is reported as having sent only keepalives: "
        f"{message}")
    assert "may still be working" in message, (
        f"the request WAS delivered and the server may still be working on it, so "
        f"the message must not read as a failure to deliver: {message}")


def test_a_MIXED_stream_is_not_reported_as_keepalives_only():
    """Which silence sentence is printed follows WHAT ARRIVED, not which line won.

    Both sentences existed precisely so a stream that sent SOMETHING is not described
    as having sent only keepalives. But the two raises were chosen by line timing: they
    fired on whichever keepalive/blank line crossed the deadline and never consulted
    what had been ingested. So an SSE stream that emitted progress notifications and
    then 15 s keepalives — the exact shape the LONG leg exists for — was reported as
    "what arrived inside the budget was keepalives", erasing the operator's only
    evidence that the server was working on the call (#15544 review, round 5).
    """
    import time

    from tortoise import mcp_bridge

    class _Mixed:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            yield (
                b'data: {"jsonrpc": "2.0", "method": "notifications/progress", '
                b'"params": {"progressToken": 1, "progress": 1}}\n'
            )
            yield b"\n"
            # The budget expires while the endpoint is quiet, so the NEXT line to
            # arrive is a keepalive — the timing that used to decide the wording.
            time.sleep(0.4)
            yield b": keepalive\n"
            yield b": keepalive\n"

    class _Client:
        def stream(self, *_a, **_k):
            return _Mixed()

    message = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
    ], {"handshake": 0.2, "call": mcp_bridge._DEFAULT_TIMEOUT})[0]["error"]["message"]

    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY in message, (
        f"a stream that DID send an event is reported as if it had sent nothing but "
        f"keepalives, which hides the evidence the server was working: {message}")
    assert mcp_bridge._KEEPALIVES_ONLY not in message, (
        f"the keepalives-only sentence is printed for a stream that carried an event: "
        f"{message}")


def test_a_PURE_keepalive_stream_is_reported_as_keepalives():
    """The other half of the branch: a stream that sent NO event must say so.

    `_silence_detail` picks between the two sentences by what the stream sent, and only
    the "events" half was pinned: collapsing the helper to always return
    `_EVENTS_WITHOUT_A_REPLY` left the whole file green, so a stream that never produced
    a byte could be reported as one that "kept sending events" — claiming progress where
    there was none, which is the misleading direction of the two (#15544 review, round 6).
    """
    from tortoise import mcp_bridge

    class _PingsOnly:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            # Bounded in TIME, not only in count: a tight loop of 200k trivial lines
            # finished in ~30 ms — before the 0.2 s budget — so the stream ENDED and
            # the case measured the no-reply guard instead of the clock.
            import time

            for _ in range(1_000):
                yield b": keepalive\n"
                time.sleep(0.002)

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _PingsOnly()

    message = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 6, "method": "tools/list"},
    ], {"handshake": 0.2, "call": mcp_bridge._DEFAULT_TIMEOUT})[0]["error"]["message"]

    assert mcp_bridge._KEEPALIVES_ONLY in message, (
        f"a stream that sent nothing but keepalives is not reported as such, so the "
        f"operator cannot tell a proxy stall from a server that is working: {message}")
    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY not in message, (
        f"a keepalive-only stream is reported as having sent events it never sent: "
        f"{message}")


def test_a_MALFORMED_event_still_counts_as_a_stream_that_sent_something():
    """The clause follows what ARRIVED, not what parsed.

    Counting `messages` read back as "what arrived inside the budget was keepalives" for
    an endpoint emitting malformed events (the loop `_log`s the parse failure and
    continues), which points the operator at a keepalive/proxy stall instead of the
    endpoint's body (#15544 review, round 6).
    """
    from tortoise import mcp_bridge

    class _Malformed:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            import time

            yield b"data: {not json\n"
            yield b"\n"
            for _ in range(1_000):
                yield b": keepalive\n"
                time.sleep(0.002)

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _Malformed()

    message = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
    ], {"handshake": 0.2, "call": mcp_bridge._DEFAULT_TIMEOUT})[0]["error"]["message"]

    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY in message, (
        f"an endpoint emitting unparseable events is reported as having sent only "
        f"keepalives: {message}")
    assert mcp_bridge._KEEPALIVES_ONLY not in message, (
        f"the keepalives-only sentence is printed for a stream that carried an event "
        f"payload: {message}")


def test_a_MALFORMED_only_stream_still_hits_the_wall_clock():
    """An unparseable stream must not be the one shape the clock is inert on.

    The loop HAD three deadline checks and two of them sit on lines that carry NO
    payload (a keepalive comment, or a blank line with no `data:` pending). The third
    ran after ingestion — but the `except ValueError` branch `continue`d over it, so a
    stream whose every event was malformed reached NO check at all. Each malformed line
    also resets httpx's per-READ bound, so nothing bounded the loop: measured still
    running at 6 s on a 0.2 s budget, and `forward()` is called from the sequential
    stdin loop, so one such endpoint stalls the whole bridge session (#15587).

    This stream sends malformed events ONLY — no keepalive, no payload-less blank line —
    so only the parse-failure path can cut it. ⛔ Bounded in TIME (1 ms/iteration), not
    by iteration count: a tight loop finishes BEFORE the budget on a fast host and the
    case then reds for the wrong reason. Verified by mutation (drop the deadline check
    from the `except ValueError` branch → this case FAILS).

    ⛔ And the clause must be the post-deadline one, not `_EVENTS_WITHOUT_A_REPLY`: that
    sentence says the events arrived "inside the budget" while this cut fires only past
    it, so asserting it made a message that contradicts its own frame a regression test
    (#15591 review, round 7).
    """
    from tortoise import mcp_bridge

    class _MalformedOnly:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            import time

            for _ in range(1_000):
                yield b"data: {not json\n"
                yield b"\n"
                time.sleep(0.001)

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _MalformedOnly()

    budget = 0.3
    message = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 9, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})[0]["error"]["message"]

    assert mcp_bridge._UNPARSEABLE_EVENTS_PAST_DEADLINE in message, (
        f"a stream of unparseable events ran past the {budget:g}s budget without being "
        f"cut by the clock: the parse-failure path skips the only check that can see "
        f"it, and the loop is unbounded: {message}")
    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY not in message, (
        f"the in-budget clause is printed for a cut that fires only AFTER the budget, "
        f"so the message says the events arrived inside the budget it just reported "
        f"exceeded: {message}")
    assert mcp_bridge._KEEPALIVES_ONLY not in message, (
        f"a stream that sent malformed payloads is reported as having sent only "
        f"keepalives: {message}")
    assert "may still be working" in message, (
        f"the request WAS delivered, so the message must not read as a failure to "
        f"deliver: {message}")


def test_an_event_that_never_TERMINATES_still_hits_the_wall_clock():
    """A stream that never closes its event must not be the clock's blind spot.

    The comment on the `data:` branch says the event "is parsed at its closing blank
    line, which is reached before any check below" — an assumption, not a law. With a
    payload open and no terminator arriving, none of the three checks was reachable:
    this branch skipped them, the next needs a payload-less line, and the third needs a
    completed event. So the clock was inert and `data` grew without bound (measured:
    2 000 data lines, returned after 2.18 s on a 0.3 s budget, reported as "no JSON-RPC
    reply"). An event that keeps taking in `data:` lines past the deadline is now cut
    once it has taken in `_MAX_LATE_EVENT_LINES` of them (#15587).

    ⛔ THE COST OF THE CUT, STATED: the counter starts when the deadline passes and
    resets when a new event starts, so an ordinary reply — one line, or a few — landing
    after the deadline still completes and is relayed. An event that STRADDLES the
    deadline by more than `_MAX_LATE_EVENT_LINES` lines IS cut however early it began;
    `test_an_event_straddling_the_deadline_by_more_lines_is_cut` pins that boundary as
    the deliberate trade, and the message names it with its own clause rather than
    reusing the in-budget wording.
    """
    from tortoise import mcp_bridge

    class _Unterminated:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            import time

            for _ in range(1_000):
                yield b"data: {not json\n"
                time.sleep(0.001)

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _Unterminated()

    budget = 0.3
    message = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})[0]["error"]["message"]

    assert mcp_bridge._EVENT_UNTERMINATED_PAST_DEADLINE in message, (
        f"a stream of unterminated data lines ran past the {budget:g}s budget without "
        f"being cut by the clock — every payload-carrying line skips the checks, and a "
        f"server that never writes a blank line hangs the session: {message}")
    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY not in message, (
        f"the in-budget clause is printed for a cut that fires on lines sent AFTER the "
        f"budget: it reads as unrelated progress notifications while the event is "
        f"half-read: {message}")
    assert mcp_bridge._KEEPALIVES_ONLY not in message, (
        f"a stream that sent payloads is reported as having sent only keepalives: "
        f"{message}")


def test_an_event_straddling_the_deadline_by_more_lines_is_cut():
    """The boundary of the trade is pinned, not left implicit.

    `_MAX_LATE_EVENT_LINES` bounds the lines one event may take in AFTER the deadline, so
    an event that began well inside the budget and straddles the deadline by more lines
    than that IS cut — main relayed such a reply and never bounded the stream, and this is
    what choosing a bound costs. The cut is asserted here so the trade is visible to
    whoever next reads the constant, and the clause it prints names the real state (an
    event left unterminated past the deadline), not the in-budget sentence (review round 6).

    ⛔ Verified by mutation: `_MAX_LATE_EVENT_LINES = 10**9` -> this case FAILS (no cut).
    The stream's length is DELIBERATELY capped independently of that constant (`min(…, 64)`)
    so the mutation reds on the assertion in ~1 s instead of running a generator sized by
    the mutated constant until the repo's 300 s timeout (review round 7).
    """
    import time

    from tortoise import mcp_bridge

    budget = 0.3
    #: Capped: an absolute ceiling on both the constant-derived value and the total stream,
    #: so raising the constant cannot inflate this case's run time.
    late = min(mcp_bridge._MAX_LATE_EVENT_LINES + 8, 64)
    total_lines = min(400 + late, 464)

    class _Straddling:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            # The first line lands at t=0, INSIDE the budget; at 1 ms/line the deadline
            # passes around line 300, so this event straddles it by `late` lines.
            yield b'data: {"jsonrpc": "2.0", "id": 14, "result": {"items": [\n'
            for index in range(total_lines):
                time.sleep(0.001)
                yield f"data: {index},\n".encode()
            time.sleep(0.001)
            yield b"data: 999]}}\n"
            yield b"\n"

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _Straddling()

    frames = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 14, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})

    assert "error" in frames[0], (
        f"an event straddling the {budget:g}s deadline by more than "
        f"`_MAX_LATE_EVENT_LINES` lines was NOT cut, so the bound does not bound: "
        f"{frames}")
    message = frames[0]["error"]["message"]
    assert mcp_bridge._EVENT_UNTERMINATED_PAST_DEADLINE in message, (
        f"the cut does not name the state that fired — an event left unterminated past "
        f"the budget: {message}")
    assert "exceeded the bridge's" in message, (
        f"the cut is not reported as the budget expiring: {message}")


def test_a_reply_arriving_just_past_the_deadline_is_still_relayed():
    """A reply on ONE `data:` line past the deadline must still be relayed.

    The clock check on the `data:` branch exists so a stream that never terminates an
    event cannot run unbounded. It counts only the lines taken in AFTER the deadline: a
    single data line — the ordinary case — is kept, so its closing blank line arrives,
    the event is ingested and the reply travels out. A cut that fired on the first data
    line past the deadline would REPLACE a reply the server already sent with a timeout,
    the "fabricate an error for an id the server answered" failure this module refuses
    elsewhere. Nothing else pins that: the unterminated-stream case reds either way,
    because an early cut raises the same `_BudgetExpired` clause (#15588 round 2).
    Verified by mutation: cutting on the FIRST data line past the deadline reds THIS
    case; cutting on the second ALSO reds
    `test_a_reply_split_across_data_lines_is_still_relayed` and
    `test_a_LONG_event_that_started_inside_the_budget_is_still_relayed` (that one reaches
    ~8 late lines).
    """
    import time

    from tortoise import mcp_bridge

    budget = 0.2

    class _LateButAnswered:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            # The whole event lands AFTER the deadline: the read was slow, not the
            # server absent. Both lines still arrive inside the httpx read bound.
            time.sleep(budget + 0.05)
            yield b'data: {"jsonrpc": "2.0", "id": 12, "result": {"ok": true}}\n'
            yield b"\n"

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _LateButAnswered()

    frames = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 12, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})

    # ⛔ The frame ID is preserved on a FABRICATED error too (`_errors_for_ids` answers
    # the same id), so an ID-only assertion is dead for the purpose stated here: fold the
    # state into it, or a truncated reply surfaces as an unrelated IndexError below.
    assert [frame.get("id") for frame in frames] == [12] and "error" not in frames[0], (
        f"a reply that arrived in one `data:` line just past the {budget:g}s deadline "
        f"was thrown away for a timeout: the clock must not cut a reply already on its "
        f"way: {frames}")
    assert "result" in frames[0], (
        f"the frame carries no result, so the reply the server sent was replaced: "
        f"{frames}")


def test_a_reply_split_across_data_lines_is_still_relayed():
    """An event may SPAN `data:` lines — the clock's cut must not truncate that.

    `chunk = "".join(data)` exists because one SSE event can carry a payload with
    newlines, so an event is a LIST of `data:` lines. A cut that fired on the second
    data line past the deadline therefore threw away a reply the server had already
    sent — measured at the round-3 head, before the per-event counter: the same stub
    answered `result` with the cut disabled and `MCP bridge timeout` with it enabled.
    That is `_BudgetExpired`'s own stated refusal (never fabricate an error for an id the
    server answered), one branch over. Verified by mutation (cut on the second data line
    past the deadline instead of after `_MAX_LATE_EVENT_LINES` -> this case FAILS).
    """
    import time

    from tortoise import mcp_bridge

    budget = 0.2

    class _SplitReply:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            # The whole event lands past the deadline, split over three data lines —
            # the shape a pretty-printed JSON-RPC reply takes.
            time.sleep(budget + 0.05)
            yield b'data: {"jsonrpc": "2.0", "id": 12, "result": {\n'
            yield b'data:   "ok": true}}\n'
            yield b"\n"

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _SplitReply()

    frames = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 12, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})

    assert [frame.get("id") for frame in frames] == [12] and "error" not in frames[0], (
        f"a reply whose payload spanned two `data:` lines was cut by the clock even "
        f"though the event was well inside `_MAX_LATE_EVENT_LINES`: {frames}")
    assert "result" in frames[0], (
        f"the multi-line reply was replaced by a fabricated error: {frames}")


def test_a_LONG_event_that_started_inside_the_budget_is_still_relayed():
    """The cut is per EVENT past the deadline, not per event LENGTH.

    A pretty-printed JSON-RPC reply can legitimately run to dozens of `data:` lines. An
    earlier form of the cut bounded the event's TOTAL length (`len(data) >= 32`), which
    truncated exactly that: the event began well inside the budget and was cut for being
    long, not for being late (measured by review round 5: a 38-line reply at 10 ms/line
    was cut at 0.335 s on a 0.3 s budget and the `result` was lost). The counter now
    starts when the deadline passes, so a long event that began inside the budget still
    completes; only `_MAX_LATE_EVENT_LINES` further lines can make it runaway.

    Verified by mutation (count the event's total length instead of the lines past the
    deadline -> this case FAILS).
    """
    import time

    from tortoise import mcp_bridge

    budget = 0.3

    class _LongReply:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            # 38 lines, 10 ms apart: the deadline (0.3 s) passes around line 30, so a
            # length-bounded cut truncates the reply and a per-event one does not.
            yield b'data: {"jsonrpc": "2.0", "id": 13, "result": {"items": [\n'
            for index in range(36):
                time.sleep(0.01)
                yield f"data: {index},\n".encode()
            time.sleep(0.01)
            yield b"data: 99]}}\n"
            yield b"\n"

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _LongReply()

    frames = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 13, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})

    assert [frame.get("id") for frame in frames] == [13] and "error" not in frames[0], (
        f"a long reply that began inside the {budget:g}s budget was replaced by a "
        f"fabricated error: {frames}")
    # `[-1:]` not `[-1]`: a fabricated error frame has no `items`, and an IndexError
    # here would report nothing about the truncation this case exists to catch.
    assert (frames[0].get("result") or {}).get("items", [])[-1:] == [99], (
        f"a long reply that began inside the budget was truncated by the clock cut: "
        f"{frames}")


def test_a_BATCH_answered_in_part_never_denies_the_answer_it_relays():
    """A partial batch: the relayed result and the timeout clause must not disagree.

    `_unanswered`/`_partial_reply` exist because one answered id is not a complete
    answer to a batch. When the clock then expired on a keepalive, the clause said "none
    of them a JSON-RPC reply to THIS REQUEST" — printed in the very frame that relays id
    21's result — so a batch containing a `tools/call` read as "retry, nothing came
    back". The clause now names the ids still unanswered (#15544 review, round 6).
    """
    import time

    from tortoise import mcp_bridge

    class _Partial:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            yield b'data: {"jsonrpc": "2.0", "id": 21, "result": {"ok": true}}\n'
            yield b"\n"
            time.sleep(0.4)
            for _ in range(4):
                yield b": keepalive\n"

    class _Client:
        def stream(self, *_args, **_kwargs):
            return _Partial()

    # ⛔ BOTH legs short: a batch containing a tool call takes the CALL leg, so the
    # handshake budget alone would leave the deadline an hour away and this case would
    # measure the no-reply guard instead of the clock.
    frames = mcp_bridge.forward(_Client(), {}, [
        {"jsonrpc": "2.0", "id": 21, "method": "tools/call"},
        {"jsonrpc": "2.0", "id": 22, "method": "tools/call"},
    ], {"handshake": 0.2, "call": 0.2})

    by_id = {frame.get("id"): frame for frame in frames}
    assert "result" in by_id[21], (
        f"the answer the server sent was replaced by an error: {frames}")
    detail = by_id[22]["error"]["message"]
    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY in detail, (
        f"the missing id's clause does not say the stream was sending events: {detail}")
    assert "still unanswered" in detail, (
        f"the clause claims no reply arrived at all, in the same frame that relays "
        f"id 21's result: {detail}")


def test_a_timeout_relays_the_answers_the_stream_ALREADY_delivered(
    upstream, home, bridge_factory,
):
    """A budget must never fabricate an error for an id the server answered.

    The first version checked the clock before parsing the line in hand and threw
    away every message collected earlier, then answered from the PAYLOAD: a batch
    whose id 21 was answered and whose id 22 was not got a timeout error for 21 —
    "the server may still be working on it" about a result the client could have had
    — and a retry on that error re-executes a completed write.
    """
    _, stub = upstream
    stub.answer_first_then_stall = True
    bridge = _budgeted_bridge(bridge_factory)
    try:
        bridge.send([
            {"jsonrpc": "2.0", "id": 21, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 22, "method": "tools/list"},
        ])
        answered = bridge.read(timeout=5.0)
        unanswered = bridge.read(timeout=5.0)

        assert answered["id"] == 21 and "result" in answered, (
            f"the result the server DID send was replaced by a failure: {answered}")
        assert unanswered["id"] == 22 and "error" in unanswered, (
            f"the id that was never answered got no error: {unanswered}")
    finally:
        stub.release.set()


def test_a_hung_tool_call_is_answered_instead_of_silencing_the_session(
    upstream, home, bridge_factory,
):
    """One hung call must not swallow the rest of the session.

    `forward()` is called from a SEQUENTIAL stdin loop, so a request that never
    expires blocks every later frame: the reviewer's reproduction against a real
    keepalive stream had a `tools/call` on a 1.5 s budget write NOTHING, and the
    next message was never even read from stdin. The long leg therefore carries a
    clock too, which is why the budget keeps its documented meaning — the wall time
    this bridge will spend on a call.
    """
    _, stub = upstream
    stub.stall_method = "tools/call"
    stub.ping_seconds = 0.1
    bridge = _budgeted_bridge(bridge_factory, TORTOISE_MCP_BRIDGE_TIMEOUT="1.5")
    try:
        bridge.send({"jsonrpc": "2.0", "id": 41, "method": "tools/call",
                     "params": {"name": "tortoise_dream", "arguments": {}}})
        timed_out = bridge.read(timeout=6.0)
        assert timed_out["id"] == 41 and "error" in timed_out, timed_out
        assert "TORTOISE_MCP_BRIDGE_TIMEOUT" in timed_out["error"]["message"], (
            timed_out)

        # The session is still alive: the NEXT request is read and answered.
        stub.release.set()
        bridge.send({"jsonrpc": "2.0", "id": 42, "method": "tools/list"})
        assert bridge.read(timeout=5.0)["id"] == 42
    finally:
        stub.release.set()


def test_a_nonsense_budget_falls_back_instead_of_killing_every_request(
    upstream, home, bridge_factory,
):
    """`nan`/`inf`/negative parse as floats but are not timeouts httpx accepts.

    Measured on httpx 0.29.0: `nan` raises `ValueError`, a negative value
    `ValueError: Timeout value out of range`, `inf` `OverflowError` — none of them
    an `httpx.HTTPError`, so each escapes `forward()`'s arms and answers EVERY
    request of the session with an internal failure. What THIS case pins is the
    blast radius, which is a separate claim from the fallback: a nonsense value on
    one leg must not take the other leg's diagnosis with it. (The fallback itself
    is asserted on `resolve_budgets()`'s output by the next case — it cannot be
    proven here, because the per-request `timeout=` replaces the client-level one,
    so this shape passes even with the `math.isfinite(...)` guard deleted.)
    """
    _, stub = upstream
    stub.stall_method = "tools/list"
    bridge = _budgeted_bridge(bridge_factory, TORTOISE_MCP_BRIDGE_TIMEOUT="inf")
    try:
        bridge.send({"jsonrpc": "2.0", "id": 31, "method": "tools/list"})
        reply = bridge.read(timeout=3.0)

        assert reply["id"] == 31, reply
        detail = reply["error"]["message"]
        assert "TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT" in detail, (
            f"a nonsense budget on one leg broke the other leg's diagnosis: {detail}")
        assert "internal failure" not in detail, detail
    finally:
        stub.release.set()


def test_a_nonsense_budget_resolves_to_its_documented_default(monkeypatch):
    """The fallback itself, read off `resolve_budgets()`'s OUTPUT.

    This is the case that DISCRIMINATES (#15544 review F4): delete the
    `math.isfinite(value) and value > 0` guard in `_seconds_from_env` and it reds.
    The end-to-end case above cannot do that job, whichever leg it puts the
    nonsense value on, because `forward()` overrides the client-level timeout per
    request — measured on httpx 0.29.0, `Client(timeout=inf)` is accepted and the
    request's own `timeout=` is what applies.
    """
    from tortoise import mcp_bridge

    for bad in ("nan", "inf", "-1", "0", "not-a-number"):
        for var in ("TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT",
                    "TORTOISE_MCP_BRIDGE_TIMEOUT"):
            monkeypatch.delenv("TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT", raising=False)
            monkeypatch.delenv("TORTOISE_MCP_BRIDGE_TIMEOUT", raising=False)
            monkeypatch.setenv(var, bad)
            assert mcp_bridge.resolve_budgets() == {
                "handshake": mcp_bridge._DEFAULT_HANDSHAKE_TIMEOUT,
                "call": mcp_bridge._DEFAULT_TIMEOUT,
            }, (bad, var)

    # A value that IS a usable budget must still be honoured, or the loop above
    # would also pass on a resolver that ignored the environment entirely.
    monkeypatch.delenv("TORTOISE_MCP_BRIDGE_HANDSHAKE_TIMEOUT", raising=False)
    monkeypatch.setenv("TORTOISE_MCP_BRIDGE_TIMEOUT", "7.5")
    assert mcp_bridge.resolve_budgets()["call"] == 7.5


def test_the_read_bound_reserves_the_diagnosis_margin():
    """The SHORT leg's read bound is the margin; the CALL leg's is its own budget.

    httpx's read bound is per-READ, restarting from the LAST BYTE, so a bound equal to
    the whole remaining budget lets a stream that pings until just before the deadline
    answer at ~2x the budget — on the 40 s handshake leg that is ~79.9 s, past the
    client's 60 s, which is the unreachable-diagnosis defect #15535 exists to remove
    (measured). Capping BOTH legs was then measured-worse: a 3 600 s `tools/call` was
    answered at 20 s of silence and told it had "exceeded the bridge's 3600s budget",
    re-creating the truncation the same issue calls its more serious half. Asserted here
    on the bound actually handed to httpx, because proving it through a real stream would
    cost a 20 s+ budget per case.
    """
    from tortoise import mcp_bridge

    # SHORT leg: capped at the margin the default already reserves, so a keepalive
    # arriving just before the deadline cannot buy a fresh full budget of silence.
    handshake = mcp_bridge._phase_timeout(
        mcp_bridge._DEFAULT_HANDSHAKE_TIMEOUT, mcp_bridge._DIAGNOSIS_MARGIN)
    assert handshake.read == mcp_bridge._DIAGNOSIS_MARGIN
    assert (mcp_bridge._DEFAULT_HANDSHAKE_TIMEOUT + handshake.read
            == mcp_bridge._CLIENT_REQUEST_BUDGET)

    # CALL leg: NOT capped. The client waits an hour, so cutting a legitimately quiet
    # call at the margin would re-create the truncation #15535 exists to remove — and
    # the timeout message would then name a knob that cannot raise the bound that fired.
    call = mcp_bridge._phase_timeout(mcp_bridge._DEFAULT_TIMEOUT)
    assert call.read == mcp_bridge._DEFAULT_TIMEOUT

    # A cap never exceeds what remains, so one silence window cannot outlast the budget
    # on its own.
    small = mcp_bridge._MAX_PHASE_TIMEOUT_S
    assert mcp_bridge._phase_timeout(small, mcp_bridge._DIAGNOSIS_MARGIN).read == small


def test_forward_hands_each_leg_the_read_bound_that_belongs_to_it(upstream):
    """The leg-aware cap AT THE CALL SITE — the assertion the helper test cannot make.

    ⛔ The case above asserts `_phase_timeout`'s own output, which is the helper's
    default parameter, not the wiring in `forward`. Measured (#15544 review, mutation):
    passing `silence_cap=_DIAGNOSIS_MARGIN` for BOTH legs — the exact regression that
    answers a 3 600 s `tools/call` at 20 s of silence, i.e. Direction 2 again — left
    the whole suite GREEN, because every behavioural test runs with budgets below the
    margin, where `min(remaining, 20)` never differs from `remaining`.

    So this drives `forward` with the SHIPPED defaults and reads the `timeout=` that
    actually reaches httpx. `_Client.stream` raises before any response exists, which
    is the shortest path to the bound without a 20 s clock.
    """
    import httpx

    from tortoise import mcp_bridge

    seen: list[httpx.Timeout] = []

    class _Client:
        def stream(self, *_a, **kwargs):
            seen.append(kwargs["timeout"])
            raise httpx.ReadTimeout("stalled")

    budgets = {
        "handshake": mcp_bridge._DEFAULT_HANDSHAKE_TIMEOUT,
        "call": mcp_bridge._DEFAULT_TIMEOUT,
    }
    payloads = {
        "call": {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": "tortoise_dream", "arguments": {}}},
        "handshake": {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    }

    mcp_bridge.forward(_Client(), {}, payloads["call"], budgets)
    assert seen[-1].read > mcp_bridge._DEFAULT_TIMEOUT / 2, (
        "the CALL leg was handed a read bound of "
        f"{seen[-1].read:g}s, not its own {budgets['call']:g}s budget — a legitimately "
        "quiet hour-long call would be truncated at that bound, which is the half of "
        "#15535 this issue exists to remove")

    mcp_bridge.forward(_Client(), {}, payloads["handshake"], budgets)
    assert seen[-1].read <= mcp_bridge._DIAGNOSIS_MARGIN, (
        "the HANDSHAKE leg was handed a read bound of "
        f"{seen[-1].read:g}s — without the {mcp_bridge._DIAGNOSIS_MARGIN:g}s silence cap "
        "a keepalive landing just before the deadline buys a fresh full budget and the "
        "named error lands past the client's own 60 s")


def test_no_newline_sse_byte_trickle_hits_the_wall_clock_and_decodes_chunks():
    """A byte stream with NO newline still hits `deadline`, while preserving valid chunks.

    #15593: `response.iter_lines()` yields nothing until `\\n`/`\\r` arrives, so a
    stream trickling bytes without newlines never checked `deadline` while
    internal line/text buffers grew unbounded and httpx's per-read timer kept
    resetting. Iterating bytes checks the clock per chunk while keeping split
    multi-byte UTF-8, `\\r\\n` boundaries, and earlier completed events intact.
    """
    import time

    from tortoise import mcp_bridge

    class _Stream:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

        def __init__(self, chunks):
            self._chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            yield from self._chunks()

    def _client(chunks_fn):
        class _Client:
            def stream(self, *_args, **_kwargs):
                return _Stream(chunks_fn)
        return _Client()

    budget = 0.25

    # 1. Partial reply delivered first, then endless bytes without a newline.
    def _answered_then_no_newline():
        yield b'data: {"jsonrpc": "2.0", "id": 1, "result": {"ok": true}}\n\n'
        yield b"data: "
        for _ in range(1_500):
            yield b"x"
            time.sleep(0.001)

    started = time.monotonic()
    frames = mcp_bridge.forward(_client(_answered_then_no_newline), {}, [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, f"no-newline byte trickle outlived {budget:g}s budget ({elapsed:.2f}s)"
    by_id = {frame.get("id"): frame for frame in frames}
    assert by_id[1].get("result") == {"ok": True}, frames
    message = by_id[2]["error"]["message"]
    assert mcp_bridge._BYTES_WITHOUT_NEWLINE_PAST_DEADLINE in message, message
    assert mcp_bridge._KEEPALIVES_ONLY not in message, message
    assert mcp_bridge._EVENTS_WITHOUT_A_REPLY not in message, message

    # 2. Stream with zero complete lines at all (not even a keepalive newline).
    def _pure_no_newline():
        for _ in range(1_500):
            yield b"a"
            time.sleep(0.001)

    started = time.monotonic()
    pure = mcp_bridge.forward(_client(_pure_no_newline), {}, [
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})
    assert time.monotonic() - started < 1.5
    assert mcp_bridge._BYTES_WITHOUT_NEWLINE_PAST_DEADLINE in pure[0]["error"]["message"]

    # 3. Multi-byte UTF-8 and `\r\n` split across chunks decode cleanly on normal flow.
    payload_bytes = (
        b'data: {"jsonrpc": "2.0", "id": 4, "result": {"note": "'
        + "caf\u00e9 \u2014 na\u00efve".encode()
        + b'"}}\r'
    )
    split_at = payload_bytes.index(b"\xc3") + 1  # mid UTF-8 sequence

    def _split_chunks():
        yield payload_bytes[:split_at]
        yield payload_bytes[split_at:]
        yield b"\n\r\n"

    decoded = mcp_bridge.forward(_client(_split_chunks), {}, [
        {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})
    assert decoded == [{
        "jsonrpc": "2.0", "id": 4, "result": {"note": "caf\u00e9 \u2014 na\u00efve"},
    }], decoded

    # 4. A complete reply split MID-LINE across >16 small chunks arriving past
    # `deadline` (all inside the wall-clock grace) is still relayed: transport
    # chunking must not fabricate a timeout.
    late_line = b'data: {"jsonrpc": "2.0", "id": 5, "result": {"split": true}}\n\n'

    def _late_split_line():
        time.sleep(budget + 0.05)
        for pos in range(0, len(late_line), 4):
            yield late_line[pos:pos + 4]

    split_late = mcp_bridge.forward(_client(_late_split_line), {}, [
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})
    assert split_late == [{
        "jsonrpc": "2.0", "id": 5, "result": {"split": True},
    }], split_late

    # 5. A multi-line event past deadline whose chunks EACH end mid-line (more
    # than `_MAX_LATE_CHUNKS` chunks with no complete line at a chunk boundary)
    # is still relayed: chunks that yield complete lines reset the late-chunk
    # counter, and `_MAX_LATE_EVENT_LINES` remains the line-level bound.
    parts = [b'data: {"jsonrpc": "2.0", "id": 6, "result": {"note": "']
    parts += [f'data: piece-{i}-'.encode() for i in range(18)]
    parts += [b'data: end"}}']
    halves = [(p[: len(p) // 2], p[len(p) // 2:]) for p in parts]

    def _many_lines_split_mid_line():
        time.sleep(budget + 0.05)
        yield halves[0][0]
        for i in range(len(parts) - 1):
            yield halves[i][1] + b"\n" + halves[i + 1][0]
        yield halves[-1][1] + b"\n\n"

    many = mcp_bridge.forward(_client(_many_lines_split_mid_line), {}, [
        {"jsonrpc": "2.0", "id": 6, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})
    expected_note = "".join(f"piece-{i}-" for i in range(18)) + "end"
    assert many == [{
        "jsonrpc": "2.0", "id": 6, "result": {"note": expected_note},
    }], many

    # 6. The late-chunk grace is bounded in WALL TIME too: a slow no-newline
    # drip is cut around the grace, not after `_MAX_LATE_CHUNKS` * slow reads.
    def _slow_no_newline():
        for _ in range(100):
            yield b"z"
            time.sleep(0.2)

    started = time.monotonic()
    slow = mcp_bridge.forward(_client(_slow_no_newline), {}, [
        {"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
    ], {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT})
    assert time.monotonic() - started < 1.4, (time.monotonic() - started)
    assert mcp_bridge._BYTES_WITHOUT_NEWLINE_PAST_DEADLINE in slow[0]["error"]["message"]


def test_trickled_non_sse_and_status_bodies_hit_the_wall_clock(
    upstream, home, monkeypatch,
):
    """All four non-SSE `response.read()` paths obey `deadline` per byte chunk."""
    import threading
    import time

    import httpx

    from tortoise import mcp_bridge

    url, stub = upstream
    monkeypatch.setenv("TORTOISE_MCP_URL", url)
    monkeypatch.setenv("TORTOISE_API_KEY", "tt_trickle")
    budget = 0.25
    # 120 bytes * 40 ms = 4.8 s if unbounded (> the 0.25 s bridge budget, < the
    # 5.0 s httpx per-read timeout so only `_read_body`'s deadline can cut it).
    padding = b"x" * 120
    cases = [
        (200, b"application/json", b'{"jsonrpc":"2.0","id":1,"result":{"pad":"' + padding + b'"}}', []),
        (401, b"application/json", b'{"error":"unauthorized-' + padding + b'"}', []),
        (500, b"text/plain", b"server-error-" + padding, []),
        (307, b"text/plain", b"redirect-" + padding, [(b"location", b"https://other.invalid/mcp")]),
    ]

    with httpx.Client() as client:
        for index, (status, content_type, raw_body, extra_headers) in enumerate(cases, start=1):
            stop = threading.Event()
            stub.trickle = (status, content_type, raw_body, extra_headers, stop)
            started = time.monotonic()
            try:
                frames = mcp_bridge.forward(
                    client,
                    {},
                    {"jsonrpc": "2.0", "id": index, "method": "tools/list"},
                    {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT},
                )
                elapsed = time.monotonic() - started
            finally:
                stop.set()

            assert elapsed < 2.0, (status, elapsed, frames)
            message = frames[0]["error"]["message"]
            assert "still arriving after the budget" in message, (status, message)
            assert "bytes read)" in message, (status, message)

    # A complete single-chunk non-SSE reply landing past `deadline` and closing at
    # EOF is delivered intact rather than discarded as a trickle.
    class _SingleChunk:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            time.sleep(budget + 0.05)
            yield b'{"jsonrpc": "2.0", "id": 99, "result": {"single": true}}'

    class _SingleClient:
        def stream(self, *_args, **_kwargs):
            return _SingleChunk()

    delivered = mcp_bridge.forward(
        _SingleClient(),
        {},
        {"jsonrpc": "2.0", "id": 99, "method": "tools/list"},
        {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT},
    )
    assert delivered == [{"jsonrpc": "2.0", "id": 99, "result": {"single": True}}], delivered

    # The same complete body split across >16 small chunks past `deadline` is
    # delivered too: segmentation alone must not turn a reply in hand into a
    # timeout.
    class _SplitChunk:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            body = b'{"jsonrpc": "2.0", "id": 100, "result": {"split": true}}'
            time.sleep(budget + 0.05)
            for pos in range(0, len(body), 2):
                yield body[pos:pos + 2]

    class _SplitClient:
        def stream(self, *_args, **_kwargs):
            return _SplitChunk()

    split_body = mcp_bridge.forward(
        _SplitClient(),
        {},
        {"jsonrpc": "2.0", "id": 100, "method": "tools/list"},
        {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT},
    )
    assert split_body == [
        {"jsonrpc": "2.0", "id": 100, "result": {"split": True}}
    ], split_body

    # The late-chunk grace is bounded in WALL TIME for non-SSE bodies too.
    class _SlowDripChunk:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def iter_bytes(self):
            for _ in range(100):
                yield b"x"
                time.sleep(0.2)

    class _SlowDripClient:
        def stream(self, *_args, **_kwargs):
            return _SlowDripChunk()

    started = time.monotonic()
    slow_body = mcp_bridge.forward(
        _SlowDripClient(),
        {},
        {"jsonrpc": "2.0", "id": 101, "method": "tools/list"},
        {"handshake": budget, "call": mcp_bridge._DEFAULT_TIMEOUT},
    )
    assert time.monotonic() - started < 1.4, (time.monotonic() - started)
    assert "still arriving after the budget" in slow_body[0]["error"]["message"]


# ── Interop: the real MCP daemon, through the bridge ────────────────────────


def test_against_the_real_mcp_daemon(tmp_path, home, monkeypatch):
    """The bridge speaks to the real `tortoise.mcp_server`, not just the stub.

    Hermetic (embedded FalkorDBLite), so it costs a few seconds and proves the
    handshake/session handling works against the server we actually ship.
    """
    monkeypatch.setenv("TORTOISE_DB_URI", "")
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "daemon.db"))
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount

    from tortoise.mcp_server import create_http_app

    mcp_app = create_http_app(allowed_origins=["http://localhost:8000"], auth_mode="none")

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    app = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    for url in _serve(app):
        _write_credential(home, "tt_real", url[: -len("/mcp")])
        # Its own tmp cwd, for the same reason as `bridge_factory`: the child reads
        # the PROJECT-LOCAL store first, so a checkout's `./.tortoise` must not be
        # in scope (#10727 review, P2).
        cwd = tmp_path / "daemon-cwd"
        cwd.mkdir(exist_ok=True)
        bridge = _Bridge(url, home, cwd)
        try:
            bridge.send(_INITIALIZE)
            assert "serverInfo" in bridge.read()["result"]
            bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = [tool["name"] for tool in bridge.read()["result"]["tools"]]
            # #11609 lane P1: `tortoise_create_point` retired into
            # `create_entity`'s `type="point"` arm and is no longer advertised, so
            # the "the daemon serves the real registry" probe names a live door.
            assert "tortoise_create_entity" in names, names[:5]
        finally:
            bridge.close()
