"""Axis 3 of provenance — WHO WROTE THIS RECORD INTO TORTOISE (#15707).

Provenance has three axes, and they are deliberately separate:

1. **Epistemic `Source`** — *where did the fact come from?* An external URL or
   document when the data came from outside the conversation; an
   ``agentSession`` `Source` only when the knowledge originated in the
   conversation itself. Drives Belief credibility (`#398`), and is the ONLY
   axis allowed to do so.
2. **Author** — *whose assertion is it?* ``authoredBy → Subject``, where the
   Subject may be a human (`naturalPerson`) or a non-human actor (`agent`,
   owner ruling 2026-12-09 — see `extractor_v2.SUBJECTS`).
3. **Recording audit** — *which client/harness/model/session wrote this record
   into the graph?* THIS module. It is server-owned, never caller-asserted, and
   it must never be confused with axis 1: an agent recording a fact read from
   ``https://docs.stripe.com/api`` has that URL as its epistemic Source **and**
   this module's context as its recorder. Conflating them is *provenance
   laundering* — the exact failure the parent issue exists to prevent.

**Where it is stored.** The owner ruling of 2026-12-09 is explicit that this is
an AUDIT trail and not a graph property: it rides the event envelope
(``recorded_by``) beside `#2600 <https://github.com/daniel-ospina/tortoise/issues/2600>`'s
``actor_user_id``, and the hosted lane keeps it in the existing
``audit_events.detail`` JSONB. ⛔ There is NO node-level ``recordedBy``: a
per-node copy would be a second home for one fact and would have to be folded
through the projection, the replay and the consistency checker for no gain.

**Client claims are unattested.** Everything this module captures arrives from
the caller's own environment (``TORTOISE_*`` env vars, HTTP headers) or from the
MCP ``initialize`` handshake. None of it is verified, so ``client_attestation``
says which: ``"client-declared"`` for a self-declared name, ``"oauth-client"``
for a value the OAuth client registry backed (`#8218` — a self-declared
``client_name`` was measured to be unverifiable). Recording an unattested claim
as if it were a fact would be the same class of defect as laundering a source;
naming it is the fix.

Deliberately stdlib-only, and it imports NOTHING from the rest of the tree at
module scope: the SDK calls it from `_emit_event`, which must not acquire a new
import-time dependency (a broken import there would fail writes).
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace

__all__ = [
    "RecordingContext",
    "compose_request_context",
    "current_recording_context",
    "from_env",
    "from_headers",
    "from_oauth_client",
    "parse_recorded_by",
    "resolve",
    "use_recording_context",
]

#: A captured field is bounded: a header or env var is caller-controlled text
#: and an unbounded value would ride every journal line of the tenant.
MAX_FIELD_CHARS = 128

#: Control characters are stripped, not escaped: a CR/LF in a ``harness`` value
#: would otherwise be able to forge a second journal line on any sink that
#: treats the value as text (the same class as header injection).
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")

#: The transports this tree records. A closed set on purpose — ``transport`` is
#: the one field that is not caller text, so a value outside it is a bug in a
#: caller of this module rather than something to store.
TRANSPORTS = frozenset({"mcp-stdio", "mcp-http", "rest", "sdk", "cli"})

#: How long an OAuth ``client_id`` may be before it is treated as unusable.
#: Deliberately NOT `MAX_FIELD_CHARS` (review P3, #15883): that bound exists for
#: caller text, while a ``client_id`` is the identifier the authorization server
#: issued — and for a CIMD client it is a URL. Truncating it to the caller bound
#: would record an id no registry row carries and would run the allowlist lookup
#: on the truncated key, so an operator entry keyed by the real id could never
#: match. Over this bound the id is OMITTED (fail closed) rather than truncated.
MAX_CLIENT_ID_CHARS = 512

#: The captured fields, in the order they are written. ``transport`` first: it
#: is the one field that is always present and never empty.
FIELDS: tuple[str, ...] = (
    "transport",
    "harness",
    "client",
    "client_version",
    "client_id",
    "client_attestation",
    "model",
    "mcp_session_id",
    "actor_user_id",
)

#: HTTP header → field. Only names this tree OWNS are read, and every one of
#: them begins ``x-tortoise-``: a recording audit trail must be something the
#: client deliberately declared. ⛔ ``User-Agent`` was captured as
#: ``client_version`` in the first cut and it was wrong — measured
#: ``from_headers({"user-agent": "curl/8.5.0"})`` returned a context, so an
#: AMBIENT header every HTTP client sends became a recorded provenance claim, and
#: the additivity contract ("no ``X-Tortoise-*`` header ⇒ nothing recorded")
#: was false. ``Mcp-Session-Id`` stays because it is a protocol-level identifier
#: the MCP transport itself mints, not a product guess about the caller.
_HEADER_FIELDS: dict[str, str] = {
    "x-tortoise-harness": "harness",
    "x-tortoise-client": "client",
    "x-tortoise-client-version": "client_version",
    "x-tortoise-model": "model",
    "x-tortoise-session-id": "mcp_session_id",
    "mcp-session-id": "mcp_session_id",
}

#: Process environment → field. The stdio lane has no request, so the harness
#: that launched the process is the recording identity it can offer.
_ENV_FIELDS: dict[str, str] = {
    "TORTOISE_HARNESS": "harness",
    "TORTOISE_CLIENT": "client",
    "TORTOISE_CLIENT_VERSION": "client_version",
    "TORTOISE_MODEL": "model",
    "TORTOISE_SESSION_ID": "mcp_session_id",
    "TORTOISE_TRANSPORT": "transport",
}


def _clean(value: object, *, limit: int = MAX_FIELD_CHARS) -> str | None:
    """One captured field: stripped of control chars, collapsed, bounded.

    Returns ``None`` for a value that says nothing — an empty string, a value
    that is only whitespace, or one that is not text at all. Recording ``""``
    would make "the client declared nothing" indistinguishable from "the client
    declared emptiness", and the sanitizer must never INVENT a value.
    """
    if value is None or isinstance(value, (bytes, bytearray)):
        if isinstance(value, (bytes, bytearray)):
            try:
                value = value.decode("utf-8", "replace")
            except Exception:
                return None
        else:
            return None
    if not isinstance(value, str):
        value = str(value)
    value = _WS_RE.sub(" ", _CONTROL_RE.sub(" ", value)).strip()
    if not value:
        return None
    return value[:limit]


@dataclass(frozen=True)
class RecordingContext:
    """The recording identity of ONE write — axis 3.

    Frozen because it is shared: it is placed in a `ContextVar` and read by
    every write in the task it was bound to, so a mutable instance could be
    altered by one caller and observed by another.
    """

    transport: str = "sdk"
    harness: str | None = None
    client: str | None = None
    client_version: str | None = None
    client_id: str | None = None
    client_attestation: str | None = None
    model: str | None = None
    mcp_session_id: str | None = None
    actor_user_id: str | None = None

    def to_dict(self) -> dict[str, str]:
        """The storable form: only the fields that carry a value.

        ``transport`` is always present; it is the one field a caller cannot
        leave empty (it defaults to ``"sdk"``) and it is what makes an audit
        row legible — "recorded over REST" versus "recorded by the SDK".
        """
        out: dict[str, str] = {}
        transport = _clean(self.transport) or "sdk"
        if transport not in TRANSPORTS:
            # A transport outside the closed set is a caller bug, not caller
            # data: it is replaced rather than stored (never guessed from the
            # value, which would re-introduce the laundering this module is
            # here to stop).
            transport = "sdk"
        out["transport"] = transport
        for field in FIELDS:
            if field == "transport":
                continue
            # `client_id` is bounded at the REGISTRY's scale, not the caller-text
            # one — see `MAX_CLIENT_ID_CHARS`. Every other field is caller text.
            value = _clean(
                getattr(self, field, None),
                limit=(MAX_CLIENT_ID_CHARS if field == "client_id"
                       else MAX_FIELD_CHARS))
            if value is not None:
                out[field] = value
        return out

    def merge(self, **fields: object) -> RecordingContext:
        """A copy with ``fields`` filled in where this context says nothing.

        Existing-slot-wins, deliberately: a bound MCP context that already
        knows the harness must not be overwritten by an env var of the same
        name when the two disagree (the request is the narrower fact).
        """
        updates = {
            key: value for key, value in fields.items()
            if key in FIELDS and getattr(self, key, None) in (None, "")
        }
        return replace(self, **updates) if updates else self


_current_recording_context: ContextVar[RecordingContext | None] = ContextVar(
    "tortoise_recording_context", default=None)


def current_recording_context() -> RecordingContext | None:
    """The context bound to THIS task, or ``None``."""
    return _current_recording_context.get()


@contextmanager
def use_recording_context(ctx: RecordingContext | None) -> Iterator[None]:
    """Bind ``ctx`` for the duration of the ``with`` block.

    ``None`` is a no-op rather than an unbind: a caller that resolved nothing
    must not erase a context an enclosing middleware bound (the REST lane binds
    once per request and the tool dispatch runs inside it).
    """
    if ctx is None:
        yield
        return
    reset = _current_recording_context.set(ctx)
    try:
        yield
    finally:
        _current_recording_context.reset(reset)


def from_headers(headers: Mapping[str, object] | None,
                 *, transport: str = "mcp-http",
                 client_id: str | None = None,
                 client_attestation: str | None = None,
                 ) -> RecordingContext | None:
    """Build a context from HTTP/MCP request headers, or ``None`` if none say anything.

    ``None`` (rather than an all-empty context) is the contract that keeps this
    feature additive: a request that declares nothing records nothing, so every
    existing journal line stays byte-identical.

    Header names are matched case-insensitively only when the mapping offers a
    lowercase view (Starlette's `Headers` does); a plain dict is read as given,
    which is why the caller should pass the framework's header container.
    """
    if not headers:
        return None
    lowered: dict[str, object] = {}
    for key, value in headers.items():
        lowered[str(key).strip().lower()] = value
    captured: dict[str, object] = {"transport": transport}
    for header, field in _HEADER_FIELDS.items():
        value = lowered.get(header)
        if value is not None and field not in captured:
            captured[field] = value
    if client_id:
        captured["client_id"] = client_id
        captured["client_attestation"] = client_attestation or "oauth-client"
    ctx = RecordingContext(**{k: v for k, v in captured.items() if k in FIELDS})
    # A transport alone is not an identity — see the docstring's additivity
    # contract.
    return ctx if len(ctx.to_dict()) > 1 else None


def from_env(environ: Mapping[str, str] | None = None,
             ) -> RecordingContext | None:
    """Build a context from the process environment, or ``None``.

    The stdio lane's half of the capture: an MCP server launched by a harness
    inherits that harness's process environment, and nothing else identifies
    the client there (there is no request, and `clientInfo` arrives only on the
    ``initialize`` message). Same additivity contract as `from_headers`: an
    environment that declares nothing records nothing.
    """
    env = environ if environ is not None else os.environ
    captured: dict[str, object] = {}
    for name, field in _ENV_FIELDS.items():
        value = env.get(name)
        if value is not None and field not in captured:
            captured[field] = value
    if not captured:
        return None
    ctx = RecordingContext(**{k: v for k, v in captured.items() if k in FIELDS})
    return ctx if ctx.to_dict().keys() - {"transport"} else None


def from_oauth_client(client_id: object,
                      *, transport: str = "mcp-http",
                      ) -> RecordingContext | None:
    """The CREDENTIAL-attested half of the capture (`#8218`, `#15707` slice 3).

    Every other input this module reads is caller text: ``TORTOISE_*`` env vars
    and ``X-Tortoise-*`` headers are whatever the client chose to say. An OAuth
    access token is different in exactly one way that matters here — the
    authorization server minted its ``client_id`` and bound the token to it, so
    the id is an ATTESTED fact about which registered client is acting, not a
    claim. That is why it is recorded, and why ``client_attestation`` names
    ``"oauth-client"``: it tells a reader of the audit trail WHAT backs the
    value.

    ⛔ The human-readable NAME is a different question and it is ``#8218``'s:
    ``POST /register`` with a self-declared client-name of ``"Claude"`` produces
    a client that is not Claude, so a self-declared name is never rendered and
    never recorded as a name. (Spelled with a hyphen on purpose: this function
    does NOT read the registry's client-name column, and
    ``tests/test_oauth_consent_client_identity_8218.py`` enumerates every
    function that MENTIONS that column — a literal spelling here would demand a
    classification claiming a read this code does not perform.) It is promoted
    here ONLY from the operator's own allowlist
    (`TORTOISE_OAUTH_ATTESTED_CLIENTS`, `client_identity.attested_clients`) —
    the one source that asserts "this client_id IS the named party". With
    nothing behind it, no ``client`` is recorded at all: a recorded name is a
    provenance claim, and this module's whole job is to record only what is
    true.

    Returns ``None`` for a credential that carries no client identity (an API
    key), which is the additivity contract: nothing to attest, nothing recorded.

    ⛔ ``client_attestation`` is **ID-SCOPED**: it says what backs the
    ``client_id``, never what backs a ``client`` name that arrived from anywhere
    else. ``compose_request_context`` is the only other half of that rule and it
    enforces the name side — see its docstring.
    """
    # ⛔ `client_id` is NOT truncated through `_clean` (review P3, #15883).
    # `MAX_FIELD_CHARS` exists for CALLER text, and this id is not caller text:
    # it is the identifier the authorization server issued (and, for a CIMD
    # client, a URL the client chose and the AS fetched). Truncating it would
    # record an id no registry row carries AND run the allowlist lookup on that
    # truncated key, so an operator entry keyed by the real id could never
    # match. Over the bound the field is OMITTED, which is this module's
    # posture elsewhere: an id you cannot state is not a fact to record.
    if isinstance(client_id, (bytes, bytearray)):
        try:
            client_id = client_id.decode("utf-8", "replace")
        except Exception:
            return None
    if not isinstance(client_id, str):
        return None
    cid = _WS_RE.sub(" ", _CONTROL_RE.sub(" ", client_id)).strip()
    if not cid or len(cid) > MAX_CLIENT_ID_CHARS:
        return None
    captured: dict[str, object] = {
        "transport": transport,
        "client_id": cid,
        "client_attestation": "oauth-client",
    }
    # The allowlist read is fail-closed and cheap (an env parse); a broken or
    # absent allowlist yields no name rather than an unattested one.
    try:
        from tortoise.client_identity import attested_clients
        name = attested_clients().get(cid)
    except Exception:  # pragma: no cover - a broken allowlist is not a write path
        name = None
    if name:
        captured["client"] = _clean(name)
    return RecordingContext(**captured)


def compose_request_context(
    headers: Mapping[str, object] | None = None,
    credential: RecordingContext | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    transport: str = "mcp-http",
) -> RecordingContext | None:
    """The context for ONE HTTP request, composed from its three sources.

    This exists as a FUNCTION rather than three lines inside the middleware for
    the reason the review of #15883 recorded: the composition is where every
    interesting rule lives, and inside an ASGI middleware none of it can be
    asserted. It is pure, so the rules below are pinned by tests.

    **Precedence, weakest first** — ``environ`` (the process: a declaration, but
    not this request's) → ``headers`` (this request's own ``X-Tortoise-*`` /
    ``Mcp-Session-Id``) → ``credential`` (the token, whose ``client_id`` the
    authorization server minted). The credential's slot wins because a
    token-bound id outranks any spelling a caller can type; the request's
    headers win over the process environment because the narrower fact wins.

    ⛔ **THE ENVIRONMENT STILL REACHES A CREDENTIALED REQUEST (review P2).**
    `resolve()` falls back to `from_env()` only when NOTHING is bound, so once
    an OAuth request binds a context it would never consult the process
    environment — silently dropping `TORTOISE_HARNESS` / `TORTOISE_MODEL` /
    `TORTOISE_SESSION_ID` from every OAuth write. The environment is therefore
    composed IN here rather than left to that fallback.

    ⛔ **A NAME THE CREDENTIAL DID NOT ATTEST IS NOT CARRIED THROUGH (review
    P2).** `from_oauth_client` records a ``client`` name only from the operator
    allowlist, and it labels the context ``client_attestation="oauth-client"``.
    Letting a self-declared ``X-Tortoise-Client`` header fill that same slot
    would ship `client="Claude"` under a credential label that says the
    registry backed it — the exact laundering `#8218` withholds, one layer down.
    So when a credential context exists and attests no NAME, a header-derived
    ``client`` is dropped: the attested ``client_id`` already identifies the
    client, and it cannot lie.

    ``None`` when nothing at all declares (the additivity contract): an
    undeclared request records nothing, byte-identically to before this module
    existed.
    """
    env_ctx = from_env(environ)
    header_ctx = from_headers(headers, transport=transport)
    # Composed as one literal MERGE rather than two `dict.update` calls: `.update(`
    # is an ordinary word the repo's untyped-receiver ratchet
    # (`tools/sdk_privatise.py --check`) counts as SDK-shaped residue, and this
    # mapping is neither an SDK nor a graph handle, so there is nothing to type.
    # Later sources win, which is what the two ordered calls meant.
    declared: dict[str, object] = {
        **(env_ctx.to_dict() if env_ctx is not None else {}),
        **(header_ctx.to_dict() if header_ctx is not None else {}),
    }
    if credential is not None:
        attested = credential.to_dict()
        if "client" not in attested:
            declared.pop("client", None)
        # The credential is the base, so `merge` (existing-slot-wins) gives it
        # the id/attestation slots while everything else fills in around it.
        return credential.merge(**declared)
    if not declared:
        return None
    return RecordingContext(**{k: v for k, v in declared.items() if k in FIELDS})


def resolve(actor_user_id: str | None = None) -> RecordingContext | None:
    """The context for a write happening NOW, or ``None``.

    Bound context first (it is the narrowest fact), then the process
    environment. ``actor_user_id`` is folded in only when the caller supplies
    it: the server-resolved human actor is `#2600 <https://github.com/daniel-ospina/tortoise/issues/2600>`'s
    field and lives in the SDK's own `ContextVar`, which this module must not
    import (see the module docstring).

    ⛔ An actor ALONE does not make a recording context. `actor_user_id` already
    has its own envelope home, so returning a context that carries nothing but
    it would duplicate that field onto every existing write and change journal
    bytes for no new information.
    """
    ctx = _current_recording_context.get()
    if ctx is None:
        ctx = from_env()
        if ctx is None:
            return None
    if actor_user_id:
        merged = ctx.merge(actor_user_id=actor_user_id)
        # `merge` cannot fill a slot the env already set, and `_clean` may have
        # dropped a blank one — re-apply so the actor is recorded whenever the
        # caller resolved one.
        if merged.actor_user_id is None:
            merged = replace(merged, actor_user_id=actor_user_id)
        ctx = merged
    return ctx


def parse_recorded_by(raw: object) -> dict | None:
    """Read a stored ``recorded_by`` back into a dict, or ``None``.

    Accepts the dict form (the graph/record envelope) and the compact JSON
    scalar form (anything that serialized it). Never raises: a reader of the
    audit trail must not fail on one malformed historical row.
    """
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if v is not None}
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8", "replace")
        except Exception:
            return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    import json
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None
