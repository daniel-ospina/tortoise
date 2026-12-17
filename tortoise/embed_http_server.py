"""#16529 — vendor-neutral HTTP embed server for spare-capacity offload.

A zero-dependency (stdlib only) :class:`http.server.ThreadingHTTPServer` that
speaks the exact JSON contract :class:`tortoise.embed_seam.ExternalBacking`
already posts, so pointing a deployment's write lane here is a URL change::

    POST /embed
    Authorization: Bearer <token>            (only when a token is configured)
    {"model": "<model id>", "texts": ["...", "..."]}

    -> 200 {"model": "<model id>", "dim": 384, "vectors": [[...], ...]}

    GET /health
    -> 503 {"status": "cold", "ready": false, ...}   while the model loads
    -> 200 {"status": "ok", "ready": true, "model": ..., "dim": ...,
            "requests": N, "texts": N, "errors": N}

Run on spare capacity (e.g. a spare cmux cell) for `$0/mo` offload::

    python -m tortoise.embed_http_server --host 0.0.0.0 --port 8765
    # then on the write lane:
    TORTOISE_EMBED_WRITE_BACKING=external
    TORTOISE_EMBED_WRITE_EXTERNAL_URL=http://<host>:8765/embed
    TORTOISE_EMBED_WRITE_EXTERNAL_TOKEN=<token>

FAIL-CLOSED CONTRACT (#5004 / #7795):

* ``400`` — invalid JSON, non-list/non-string ``texts``, or a ``model`` that
  does not match the server's loaded model;
* ``401`` — missing or wrong ``Bearer`` token (``hmac.compare_digest``) when a
  token is configured;
* ``413`` — ``len(texts) > max_batch`` (the server's bound, default 32);
* ``503`` — the encoder is not ready (cold start or failed load);
* ``500`` — the encoder raised (counted in ``errors``);

Nothing is silently coerced or partially answered. The server never loads a
second encoder per request: one ``EmbeddingModel`` is preloaded once and
``ensure_embed_threads()`` is re-asserted on the request thread before every
forward pass (#10296 — the thread pin follows the calling thread).
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import http.server
import io
import json
import logging
import os
import socket
import threading
import time
import urllib.parse
from typing import Any

LOGGER = logging.getLogger(__name__)

ENV_HTTP_TOKEN = "TORTOISE_EMBED_HTTP_TOKEN"
DEFAULT_MAX_BATCH = 32
MAX_BODY_BYTES = 8 * 1024 * 1024


class _State:
    """Encoder + counters shared by the server and its handler threads."""

    def __init__(self, *, encoder: Any = None, model: str,
                 dim: int | None = None, token: str | None = None,
                 max_batch: int = DEFAULT_MAX_BATCH) -> None:
        self._lock = threading.Lock()
        self.encoder = encoder
        self.model = model
        self.dim = dim
        self.token = token
        self.max_batch = max(1, int(max_batch))
        self.ready = encoder is not None
        self.requests = 0
        self.texts = 0
        self.errors = 0
        self.last_error: str | None = None
        if self.ready:
            self._resolve_dim()

    def _resolve_dim(self) -> None:
        if self.dim is not None:
            return
        for attr in ("dim", "dimension", "embedding_dim"):
            value = getattr(self.encoder, attr, None)
            if isinstance(value, int) and value > 0:
                self.dim = value
                return
        try:
            from .embeddings import EMBEDDING_DIM

            self.dim = int(EMBEDDING_DIM)
        except Exception:
            self.dim = None

    def preload(self) -> None:
        """Load the local encoder once, off the server's accept path."""
        if self.encoder is not None:
            with self._lock:
                self.ready = True
            return
        try:
            from .embeddings import EmbeddingModel, ensure_embed_threads

            model = EmbeddingModel.get()
            ensure_embed_threads()
            if model is None:
                with self._lock:
                    self.last_error = "EmbeddingModel.get() returned None"
                return
            with self._lock:
                self.encoder = model
                self.ready = True
                self._resolve_dim()
        except Exception as exc:
            with self._lock:
                # Exception TYPE only: `snapshot()` is served by the
                # UNAUTHENTICATED `/health` route, so raw message text
                # (paths, encoder internals) must not leave the process.
                self.last_error = f"preload failed: {type(exc).__name__}"[:400]
            LOGGER.warning("embed_http_server: preload failed: %s", exc)

    def note_request(self) -> None:
        with self._lock:
            self.requests += 1

    def note_error(self, message: str) -> None:
        with self._lock:
            self.errors += 1
            self.last_error = message[:400]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ready": self.ready,
                "model": self.model,
                "dim": self.dim,
                "requests": self.requests,
                "texts": self.texts,
                "errors": self.errors,
                "last_error": self.last_error,
            }

    def encode(self, texts: list[str]) -> list[list[float]]:
        with self._lock:
            encoder = self.encoder
            ready = self.ready
        if not ready or encoder is None:
            raise RuntimeError("encoder not ready")
        try:
            from .embeddings import ensure_embed_threads

            ensure_embed_threads()
        except Exception:
            pass
        if hasattr(encoder, "encode"):
            try:
                rows = encoder.encode(texts, show_progress_bar=False)
            except TypeError:
                rows = encoder.encode(texts)
        elif callable(encoder):
            rows = encoder(texts)
        else:
            raise RuntimeError("configured encoder is not callable")
        out: list[list[float]] = []
        for row in rows:
            if hasattr(row, "tolist"):
                row = row.tolist()
            vector = [float(x) for x in row]
            if not vector:
                raise RuntimeError("encoder returned an EMPTY vector row")
            out.append(vector)
        if len(out) != len(texts):
            raise RuntimeError(
                f"encoder returned {len(out)} row(s) for {len(texts)} "
                f"text(s)")
        return out


class _DeadlineReader(io.RawIOBase):
    """Socket reader enforcing a WHOLE-REQUEST wall-clock deadline.

    `BaseHTTPRequestHandler.timeout` alone is a per-`recv` inactivity timeout:
    a client trickling one byte per `<timeout>` resets it forever (slowloris)
    and pins a handler slot. This reader re-checks the absolute deadline and
    re-arms the socket timeout on EVERY recv, including the many reads inside
    one `readline()` of a header line, so the whole request (headers + body)
    is bounded.
    """

    def __init__(self, sock: Any, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")
        self._sock.settimeout(remaining)
        return self._sock.recv_into(b)


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "TortoiseEmbedHTTP/1.0"
    # A slow/idle client must not pin a handler thread forever.
    timeout = 30

    def setup(self) -> None:
        # The `timeout` bound must cover the WHOLE request, not one idle recv:
        # a byte-at-a-time client otherwise keeps resetting a per-recv timeout
        # until all `max_connections` handler slots are held (slowloris).
        super().setup()
        deadline = time.monotonic() + float(self.timeout or 30.0)
        with contextlib.suppress(Exception):
            self.rfile.close()
        self.rfile = io.BufferedReader(_DeadlineReader(self.connection, deadline))

    def log_message(self, *args: Any) -> None:
        return None

    # ── helpers ────────────────────────────────────────────────────────────

    @property
    def _state(self) -> _State:
        return self.server.state           # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: dict[str, Any], *,
                   headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _drain_request_body(self) -> None:
        """Consume an uploaded body BEFORE answering an early error.

        `finish()` closes the socket, and the kernel RSTs a connection closed
        with unread data in its receive buffer — so a client uploading a legal
        body never reads the 400/401/503 answer and reports a transport error
        instead (indistinguishable from an unreachable endpoint). Drain up to
        twice the documented body cap: bounded work, and the whole-request
        deadline still bounds a slow upload.
        """
        try:
            length = int(self.headers.get("content-length", "0") or "0")
        except (TypeError, ValueError):
            return
        if length <= 0:
            return
        remaining = min(length, 2 * MAX_BODY_BYTES)
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(65536, remaining))
            except Exception:
                return
            if not chunk:
                return
            remaining -= len(chunk)

    def _authorized(self) -> bool:
        token = self._state.token
        if not token:
            return True
        header = self.headers.get("authorization") or ""
        prefix = "Bearer "
        if not header.startswith(prefix):
            return False
        # Compare BYTES: `hmac.compare_digest` raises TypeError on str input
        # with non-ASCII characters (a latin-1-decoded header can carry them),
        # which would crash the handler instead of answering 401 (#16529 review).
        try:
            supplied = header[len(prefix):].encode("utf-8", "surrogateescape")
            expected = token.encode("utf-8", "surrogateescape")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(supplied, expected)

    # ── routes ─────────────────────────────────────────────────────────────

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path != "/health":
            self._send_json(404, {"error": "not found"})
            return
        state = self._state.snapshot()
        if not state["ready"]:
            self._send_json(503, {"status": "cold", **state})
            return
        self._send_json(200, {"status": "ok", **state})

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path != "/embed":
            self._drain_request_body()
            self._send_json(404, {"error": "not found"})
            return
        state = self._state
        state.note_request()
        if not self._authorized():
            self._drain_request_body()
            state.note_error("unauthorized")
            self._send_json(401, {"error": "unauthorized"},
                            headers={"WWW-Authenticate": "Bearer"})
            return
        if not state.ready:
            self._drain_request_body()
            state.note_error("encoder not ready")
            self._send_json(503, {"error": "encoder not ready",
                                  "status": "cold"})
            return
        try:
            length = int(self.headers.get("content-length", "0") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY_BYTES:
            self._drain_request_body()
            state.note_error("invalid content-length")
            self._send_json(400, {"error": "invalid body length"})
            return
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            state.note_error(f"invalid json: {type(exc).__name__}")
            self._send_json(400, {"error": f"invalid JSON: {exc}"})
            return
        if not isinstance(body, dict):
            state.note_error("body is not an object")
            self._send_json(400, {"error": "body must be a JSON object"})
            return
        if body.get("model") != state.model:
            state.note_error("model mismatch")
            self._send_json(400, {
                "error": f"model mismatch: expected {state.model!r}"})
            return
        texts = body.get("texts")
        if not isinstance(texts, list) or any(
                not isinstance(t, str) for t in texts):
            state.note_error("texts must be a list of strings")
            self._send_json(400, {"error": "texts must be a list of strings"})
            return
        if len(texts) > state.max_batch:
            state.note_error("batch too large")
            self._send_json(413, {
                "error": f"batch of {len(texts)} exceeds max_batch "
                         f"{state.max_batch}"})
            return
        try:
            vectors = state.encode(texts)
        except Exception as exc:
            state.note_error(f"encode failed: {type(exc).__name__}")
            self._send_json(500, {"error": f"encode failed: {exc}"})
            return
        dim = len(vectors[0]) if vectors else state.dim
        with state._lock:
            if dim:
                state.dim = dim
            state.texts += len(texts)
        self._send_json(200, {
            "model": state.model,
            "dim": dim,
            "vectors": vectors,
        })


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Bound concurrent handler threads: the documented deployment binds
    # 0.0.0.0 on a spare cell, and ThreadingHTTPServer is otherwise unbounded.
    max_connections = 32

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(self.max_connections)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            # Over the concurrency cap: refuse the connection rather than queue
            # unbounded work (fail-closed).
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _ServerV6(_Server):
    address_family = socket.AF_INET6


class EmbedHttpServer:
    """Owning wrapper for the threaded server (constructible in tests)."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 0,
                 encoder: Any = None, model: str | None = None,
                 dim: int | None = None, token: str | None = None,
                 max_batch: int = DEFAULT_MAX_BATCH) -> None:
        if model is None:
            from .embeddings import EMBEDDING_MODEL

            model = EMBEDDING_MODEL
        if token is not None and not token.strip():
            raise ValueError(
                "embed_http_server: an explicitly empty Bearer token is refused "
                "(it would silently disable authentication); unset it to run "
                "without auth on a loopback bind, or supply a non-empty token")
        if host not in ("127.0.0.1", "localhost", "::1") and not token:
            raise ValueError(
                f"embed_http_server: refusing to bind {host!r} without a Bearer "
                "token (fail-closed: a non-loopback embed endpoint requires auth)")
        self._state = _State(encoder=encoder, model=model, dim=dim,
                             token=token, max_batch=max_batch)
        server_cls = _ServerV6 if ":" in host else _Server
        self._server = server_cls((host, port), _Handler)
        self._server.state = self._state       # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None
        self._preload_thread: threading.Thread | None = None
        self._serve_loop_started = False
        self._stop_requested = threading.Event()
        self._loop_decided = threading.Event()
        self._server_entered = threading.Event()

    @property
    def state(self) -> _State:
        return self._state

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        if isinstance(host, bytes):
            host = host.decode("utf-8", "replace")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"          # IPv6 literal (e.g. ::1) needs brackets
        return f"http://{host}:{port}"

    @property
    def embed_url(self) -> str:
        return self.url + "/embed"

    def start(self, *, preload: bool = True) -> EmbedHttpServer:
        """Start serving; cold (503) until an injected/preloaded model is ready."""
        self._stop_requested.clear()
        self._loop_decided.clear()
        self._server_entered.clear()
        if preload and self._state.encoder is None:
            self._preload_thread = threading.Thread(
                target=self._state.preload, name="embed-http-preload",
                daemon=True)
            self._preload_thread.start()
        self._thread = threading.Thread(
            target=self._serve_loop, name="embed-http-server", daemon=True)
        self._thread.start()
        return self

    def _serve_loop(self) -> None:
        self._serve_loop_started = True
        # Decide ONCE whether this loop will enter serve_forever before
        # shutdown() can race it: a stop requested during start() must not let
        # the thread call serve_forever() on a socket that was already closed.
        will_serve = not self._stop_requested.is_set()
        if will_serve:
            self._server_entered.set()
        self._loop_decided.set()
        if not will_serve:
            return
        self._server.serve_forever()

    def serve_forever(self) -> None:
        self._serve_loop_started = True
        self._stop_requested.clear()
        self._loop_decided.set()
        self._server_entered.set()
        self._server.serve_forever()

    def shutdown(self) -> None:
        # `BaseServer.shutdown()` blocks until `serve_forever()` exits: calling
        # it on a server whose loop never entered would hang shutdown forever,
        # so coordinate with the loop's own start decision (`_loop_decided`) and
        # call `shutdown()` only when `serve_forever()` was (or is about to be)
        # entered. `server_close()` always runs to release the bound socket.
        self._stop_requested.set()
        thread = self._thread
        if thread is not None:
            self._loop_decided.wait(timeout=5)
        if (self._server_entered.is_set()
                and (thread is None or thread.is_alive())):
            self._server.shutdown()
        self._server.server_close()
        if thread is not None:
            thread.join(timeout=5)
            self._thread = None
        self._serve_loop_started = False

    def __enter__(self) -> EmbedHttpServer:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.shutdown()
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tortoise.embed_http_server",
        description="Vendor-neutral HTTP embed server (#16529)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--model", default=None,
                        help="model id clients must send (default: EMBEDDING_MODEL)")
    parser.add_argument("--token", default=os.environ.get(ENV_HTTP_TOKEN),
                        help=f"optional Bearer token (default: ${ENV_HTTP_TOKEN})")
    parser.add_argument("--max-batch", type=int, default=DEFAULT_MAX_BATCH)
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("TORTOISE_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    model = args.model
    if model is None:
        from .embeddings import EMBEDDING_MODEL

        model = EMBEDDING_MODEL
    server = EmbedHttpServer(
        host=args.host, port=args.port, model=model, token=args.token,
        max_batch=max(1, args.max_batch))
    server._preload_thread = threading.Thread(
        target=server._state.preload, name="embed-http-preload", daemon=True)
    server._preload_thread.start()
    LOGGER.info(
        "embed_http_server listening on %s (model=%s, max_batch=%d, token=%s)",
        server.url, model, max(1, args.max_batch),
        "set" if args.token else "unset")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
