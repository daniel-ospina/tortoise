"""S0a — source identity: NORMALIZE + HASH (extractor v4, step S0a).

This module is the single mechanical implementation of the design's
``S0a NORMALIZE + HASH`` step (``EXTRACTOR-V4-ARCHITECTURE.md`` §4.2,
``STORAGE-ARCHITECTURE.md`` §9.4).  It runs **before S1**, is **pure**
(no model call, no graph access) and is the key S0b registers sources by.

Why it exists
-------------
Source dedup is the largest single volume lever in the write path: every
derived row inherits from a source, so one duplicate source mints a whole
duplicate chain (~6.6 derived rows per source, measured).  Today the write
path keys sources on the **raw incoming URL**
(``projection.entities._upsert_source``), so the same document reached by
two spellings becomes two ``:Source`` nodes.

⛔ Identity is NEVER a vector
-----------------------------
Embedding similarity detects the **same TOPIC**, not the **same document** —
it will happily merge two unrelated sources about pricing
(``STORAGE-ARCHITECTURE.md`` §9.4 ③).  Nothing in this module touches an
embedding; identity is a canonicalised URL plus a content hash.

What "same source" means (the recorded decision)
------------------------------------------------
* **The registration key is the canonicalised URL.**
* **The content hash is a VERSION STAMP, not the key.**  A re-fetched source
  whose body changed is a new *version* on the *same* node (the existing
  contentHash/version bump, matching T6), **not** a new source.
* **Disagreement policy:** URL-equal + hash-different ⇒ one source, new
  version.  URL-different + hash-equal ⇒ a *mirrored* document — recorded as
  an alias but **not** auto-merged across hosts, because a mirror is a
  provenance judgement and a false merge costs more than a kept
  near-duplicate (``EXTRACTOR-V4-ARCHITECTURE.md`` §16.4).
* A source is **immutable evidence** (the raw layer is append-only), so dedup
  is an **identity registration**, never a row deletion.

Conservatism (deliberate, and it is the design's own rule)
----------------------------------------------------------
The normalisation collapses only differences that **cannot** change which
resource is addressed: case, a fragment, a default port, a trailing slash,
tracking parameters, and query-parameter order.  It deliberately does **not**
equate ``http`` with ``https`` and does **not** strip ``www.`` — those can be
genuinely different resources, and §4.2's rule is that **losslessness outranks
cost**.  The dedup report (``tools/source_dedup_report.py``) surfaces those as
mirror *candidates* for a human/provenance decision instead of guessing.

Non-network identities are returned **unchanged**: ``session:<id>`` and
``corpus://…`` are already canonical identities owned by
``file_indexer.derive_session_source_url`` / ``derive_source_url``.  Running
them through URL normalisation would be a category error and could alias a
session Source onto a corpus-indexed one.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

__all__ = [
    "SOURCE_ID_PREFIX",
    "SourceIdentity",
    "SourceKey",
    "compute_content_hash",
    "deterministic_source_id",
    "mint_source_id",
    "normalize_source_url",
    "resolve_source",
    "resolve_source_id",
    "resolve_source_key",
    "source_identity",
]

#: Schemes whose URLs this module canonicalises.  Anything else is treated as
#: an opaque, already-canonical identity and returned verbatim.
_NETWORK_SCHEMES = frozenset({"http", "https"})

#: Query parameters that never change which document is addressed — they are
#: campaign/referrer plumbing.  Kept deliberately narrow: generic names like
#: ``ref`` / ``source`` / ``si`` CAN be semantic on real APIs and are **not**
#: stripped (a false merge costs more than a kept duplicate, §16.4).
_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_reader", "utm_creative_format",
    "utm_marketing_tactic", "utm_source_platform",
    "fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid",
    "mc_cid", "mc_eid", "igshid", "mkt_tok", "_hsenc", "_hsmi",
    "yclid", "twclid", "vero_id",
})

#: Default ports are not part of the identity.
_DEFAULT_PORTS = {"http": 80, "https": 443}

#: Content-hash algorithm.  sha256 is the existing provenance-anchor choice
#: (#4005); this module is the single canonical primitive for new hashes.
_CONTENT_HASH_ALGO = "sha256"

#: The prefix every canonical `:Source` id carries. A `:Source` is EVIDENCE, not
#: an epistemic node, so its id is not a bare ULID: the prefix makes the label
#: legible from the key alone (the same reason `doc_`/`corpus://`/`session:`
#: spell their kinds) and keeps a Source id from ever colliding with a Point's.
SOURCE_ID_PREFIX = "src_"

#: How many hex digits of the canonical-url digest the DETERMINISTIC id keeps.
#: 16 hex = 64 bits: a collision needs ~4 billion distinct source identities,
#: and the value is only ever compared, never parsed.
_DETERMINISTIC_ID_HEX = 16


def normalize_source_url(url: str) -> str:
    """Return the canonical identity form of ``url`` (S0a).

    Network URLs are lower-cased, fragment-stripped, default-port-stripped,
    tracking-param-stripped, query-sorted and trailing-slash-stripped.  A
    non-network identity (or an unparseable value) is returned **unchanged**.

    The function is **idempotent on well-formed input and on realistic
    malformed input** (fuzzed: 0 non-idempotent cases over 120k realistic
    values).  It never raises: an unparseable value is returned unchanged.

    >>> normalize_source_url("HTTPS://Example.COM/a/b/?utm_source=x&b=2&a=1#frag")
    'https://example.com/a/b?a=1&b=2'
    >>> normalize_source_url("session:abc-123")
    'session:abc-123'
    """
    if not isinstance(url, str) or not url:
        return url

    # A non-network identity is already canonical and is NOT a URL we own.
    # Check the scheme prefix explicitly so a colon inside a path/name cannot
    # be mistaken for a scheme (e.g. a ``corpus://`` name or ``session:x``).
    scheme_sep = url.find(":")
    if scheme_sep <= 0:
        return url
    scheme = url[:scheme_sep].lower()
    if scheme not in _NETWORK_SCHEMES:
        return url

    try:
        parts = urlsplit(url)
    except ValueError:
        # Malformed (e.g. a dangling IPv6 bracket) — never raise on the write
        # path; the raw value is a valid identity and is left untouched.
        return url
    if parts.scheme.lower() not in _NETWORK_SCHEMES:
        return url

    host = (parts.hostname or "").lower()
    if not host:
        return url
    if ":" in host:  # IPv6 literal — urlsplit strips the brackets
        host = f"[{host}]"
    # Preserve a non-default port; drop a default one.  ``parts.port`` raises
    # ValueError on a malformed port — treat that as "leave the url alone".
    try:
        port = parts.port
    except ValueError:
        return url
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        host = f"{host}:{port}"

    # Path: empty -> "/", collapse repeated "/", strip a trailing "/" (but
    # never reduce the root to "").
    path = parts.path or "/"
    while "//" in path:
        path = path.replace("//", "/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    if not path:
        path = "/"

    # Query: drop tracking params, sort the rest for a deterministic form.
    kept = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    ]
    kept.sort()
    query = urlencode(kept)

    # Fragment is dropped: it never selects a different document.
    return urlunsplit((scheme, host, path, query, ""))


def compute_content_hash(data: str | bytes) -> str:
    """Return the canonical content hash of ``data`` (S0a, the HASH half).

    ``data`` is hashed as UTF-8 when it is a string and as raw bytes when it is
    already bytes.  The returned value is a lowercase hex digest.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.new(_CONTENT_HASH_ALGO, data).hexdigest()


@dataclass(frozen=True)
class SourceIdentity:
    """The resolved identity of a source, as S0b registers it.

    ``canonical_url`` is the registration key (``normalize_source_url``);
    ``content_hash`` is the **version stamp** (may be ``None`` when the caller
    carries no anchor — an absent anchor must stay absent, never ``""``, so an
    anchored commit followed by an anchorless one does not wipe the anchor).
    ``raw_url`` is the caller's original string, preserved for provenance.
    """

    raw_url: str
    canonical_url: str
    content_hash: str | None = None

    @property
    def is_network(self) -> bool:
        """True when the raw value is a network URL this module canonicalises."""
        scheme_sep = self.raw_url.find(":")
        if scheme_sep <= 0:
            return False
        return self.raw_url[:scheme_sep].lower() in _NETWORK_SCHEMES


def _is_source_delivery(event: Mapping[str, object]) -> bool:
    if event.get("type") == "EntityMutated":
        return event.get("label") == "Source"
    return event.get("type") in ("SourceCreated", "SourceVersioned") or (
        event.get("type") == "EntityKindSet"
        and (event.get("entity_label") or event.get("entityLabel") or event.get("label")) == "Source"
    )


@dataclass
class _SourceDelivery:
    """A private receipt for one live fold, never part of the journal."""

    tenant: tuple[str, str] | None
    digest: str
    position: int | None = None
    owner: str | None = None
    capture: str | None = None
    projection: object | None = None

    def binding(self, identity: SourceEditIdentity, identified: bool) -> tuple[str, str]:
        # One node per ID or anonymous position. Journal readback has
        # the same operation prefix but loses the ID and carries DB time.
        token = identity.digest if identified else f"{identity.prefix}position:{self.position}"
        instant = source_edit_identity({"ts": self.capture}).instant
        return "skos:SourceEdit:" + token, "skos:SourceEdit:" + identity.prefix + str(instant)


_source_delivery: ContextVar[_SourceDelivery | None] = ContextVar("source_delivery", default=None)


def _is_session_delivery(event: Mapping[str, object]) -> bool:
    return event.get("type") in ("SessionRecorded", "SessionDeleted")


@dataclass
class _SessionDelivery:
    """A private receipt for one live Session lifecycle fold."""

    tenant: tuple[str, str] | None
    digest: str
    session_id: str | None = None
    kind: str = ""
    position: int | None = None
    applied: bool | None = None
    persisted: bool | None = None
    alias_digests: tuple[str, ...] = ()
    projection: object | None = None


_session_delivery: ContextVar[_SessionDelivery | None] = ContextVar(
    "session_delivery", default=None)


def session_edit_identity(event: Mapping[str, object]) -> SourceEditIdentity:
    """The deterministic anonymous retry key for a Session lifecycle event.

    Uses the same envelope-independent payload hash as Source edits; the
    record type is part of the payload so SessionRecorded and SessionDeleted
    can never collide on one digest.
    """
    return source_edit_identity(event)


def session_delivery_tokens(
    identity: SourceEditIdentity, *, identified: bool = False,
) -> list[str]:
    """Every digest token that identifies one Session delivery.

    A journal read-back drops ``event_id`` and may add its own capture time, so
    a delivery needs its less specific spellings when writing markers. When
    LOOKING UP an event that still carries its own ``event_id``, only its
    precise digest is trusted: the journal alias and the undated payload alias
    are shared across distinct identified deliveries, so matching them would
    refuse a genuinely new incarnation.
    """
    tokens = [identity.digest]
    if not identified:
        if identity.journal_alias and identity.journal_alias not in tokens:
            tokens.append(identity.journal_alias)
        if (identity.instant is None
                and identity.undated_alias not in tokens):
            tokens.append(identity.undated_alias)
    return tokens


def session_digest_is_undated(digest: str) -> bool:
    """True when a delivery digest is the undated ``<payload>:<id>`` shape."""
    parts = digest.split(":")
    return len(parts) == 2 and len(parts[0]) == 64 and len(parts[1]) == 64


def session_delivery_binding_tokens(digest: str) -> list[str]:
    """Marker tokens a stored binding digest stands for.

    An undated identification digest is ``<payload-hash>:<identifier-hash>``;
    its journal read-back spelling (an anonymous undated event) is the
    payload's undated alias ``<payload-hash>:sha256(b"")``.  Dated digests
    carry a timestamp and are already precise.
    """
    tokens = [digest]
    if session_digest_is_undated(digest):
        alias = digest[:65] + hashlib.sha256(b"").hexdigest()
        if alias not in tokens:
            tokens.append(alias)
    return tokens


@dataclass(frozen=True)
class SourceEditIdentity:
    """The caller's retry key and the less specific spelling a journal can return."""

    prefix: str
    instant: str | None
    digest: str
    journal_alias: str | None

    @property
    def undated_alias(self) -> str:
        """The original payload without a capture time or event ID."""
        return self.prefix + hashlib.sha256(b"").hexdigest()


def source_edit_identity(event: Mapping[str, object], *, registration: bool = False) -> SourceEditIdentity:
    """Use one UTC instant for comparison and hashing. A payload seq is never authoritative."""
    payload = {k: v for k, v in event.items()
               if k not in {"ts", "seq", "event_id", "initiated_by", "projection_version"}}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    prefix = ("registration:" if registration else "") + hashlib.sha256(encoded.encode()).hexdigest() + ":"
    capture = event.get("ts")
    event_id = str(event.get("event_id") or "")
    identifier = hashlib.sha256(event_id.encode(errors="surrogatepass")).hexdigest()
    if not isinstance(capture, str) or not capture:
        # Keep existing undated keys. The journal generates its own capture time.
        return SourceEditIdentity(prefix, None, prefix + identifier, None)
    try:
        instant = datetime.fromisoformat(capture)
        # PostgreSQL rounds fractional seconds to the nearest microsecond
        # (ties to even). fromisoformat truncates instead. Preserve the
        # journal's actual instant, including carry into the next second.
        fraction = re.search(r"[.,]([0-9]{7,})(?=Z|[+-]|$)", capture)
        if fraction:
            micros = round(float("0." + fraction.group(1)) * 1_000_000)
            instant += timedelta(microseconds=micros - instant.microsecond)
        if instant.tzinfo is not None:
            instant = instant.astimezone(UTC).replace(tzinfo=None)
    except (ValueError, OverflowError):
        stamp = None
        dated = prefix + hashlib.sha256(capture.encode(errors="surrogatepass")).hexdigest()
    else:
        stamp = instant.isoformat(timespec="microseconds")
        dated = prefix + stamp
    # The unqualified key remains the historical anonymous spelling. The
    # journal drops event_id, so several identified edits can share that alias.
    if event_id:
        return SourceEditIdentity(prefix, stamp, dated + ":event:" + identifier, dated)
    return SourceEditIdentity(prefix, stamp, dated, None)


def source_edit_digest(event: Mapping[str, object]) -> str:
    return source_edit_identity(event).digest


def source_registration_key(event: Mapping[str, object]) -> str:
    """Each registration adopts once, even if its URL or owner later changes."""
    return source_edit_identity(event, registration=True).digest


def deterministic_source_id(url: str) -> str:
    """The DETERMINISTIC canonical id for ``url`` -- ``src_<sha256(canon)[:16]>``.

    This is the id a `:Source` gets when NOTHING recorded one AND no node is
    there to reproduce it: a fold-time stub (``projection.edges._mint_source_stub``)
    and a fold of an id-less legacy journal line. It is derived from the
    CANONICAL url, so two spellings of one identity derive ONE id, and running
    it twice -- live, then on replay -- yields the same value.

    ⛔ NOT for a node that already EXISTS. A pre-#15735 graph node healed on
    touch takes its OWN url as its id (`_heal_source_id`, `s.id = coalesce(s.id,
    $u)`) and the record's migration backfills the same way
    (`SET id = coalesce(url, canonical_url)`). Both are reproducing an identity
    a pre-slice journal line and record row ALREADY name (the source key was the
    url), so deriving here would re-key them off it -- the exact re-key class
    this slice removes, measured as live `src_c1808e…` vs replay
    `session:legacy-1`.
    """
    canonical = normalize_source_url(url)
    if not isinstance(canonical, str):
        canonical = "" if canonical is None else str(canonical)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{SOURCE_ID_PREFIX}{digest[:_DETERMINISTIC_ID_HEX]}"


def _trust_source_stub(seed: dict) -> dict:
    """Only the creation fields of a provenance stub, for both replay stores."""
    url = seed["url"]
    props = {"url": url, "canonicalUrl": normalize_source_url(url), "urlAliases": [url],
             "title": url, "contentHash": ""}
    if url.startswith("session:"):
        props["is_episodic"] = True
    for key in ("sourceKind", "kindConceptId", "ingestedAt"):
        if seed.get(key) is not None:
            props[key] = seed[key]
    return props


def mint_source_id() -> str:
    """A fresh OPAQUE canonical `:Source` id -- ``src_<ulid>``.

    Minted by an EXPLICIT write door (``create_source``, ``create_document``,
    the connector materialization) which records it in its journal event, so the
    value is CARRIED rather than re-derived. A door never mints this inside a
    fold or a replay: there, an absent id is a signal that nothing recorded one,
    and :func:`deterministic_source_id` is the answer to that.
    """
    from tortoise.ids import ulid

    return f"{SOURCE_ID_PREFIX}{ulid()}"


def source_identity(url: str, content_hash: str | None = None) -> SourceIdentity:
    """Resolve ``url`` (and optional content hash) to a :class:`SourceIdentity`.

    This is the single call S0b makes at registration; see the module
    docstring for the same-source semantics.
    """
    return SourceIdentity(
        raw_url=url,
        canonical_url=normalize_source_url(url),
        content_hash=content_hash,
    )


@dataclass(frozen=True)
class SourceKey:
    """The pair a `:Source` write needs: the IMMUTABLE ``id`` and the ``url``.

    ``id`` is the canonical key every MERGE/MATCH addresses (#15702 slice 2);
    ``url`` is the mutable LOOKUP property (and the value `url`-keyed readers
    still resolve), never the identity.
    """

    id: str
    url: str
    #: True when a `:Source` row ALREADY exists for this identity — the caller
    #: must then use `id` (the node's own canonical id) rather than a value it
    #: was about to mint, or it would create a second node beside it.
    exists: bool = False
    #: The raw spelling to record as an ALIAS (``urlAliases``) — which is the
    #: caller's string, EXCEPT when the caller named the node by its IDENTITY.
    #:
    #: ⛔ AN IDENTITY IS NOT A SPELLING, and the bundle pipeline is the path that
    #: proves it: it resolves a `sources[]` ref to the record's canonical `id`
    #: and hands that to the url-shaped `_link_source`, so the writers were
    #: appending `src_…` to `urlAliases` — a value that can never be a URL, that
    #: `source_dedup_report` would propose as a mirror spelling, and that made a
    #: bulk and a granular ingest of ONE bundle differ in a property the
    #: isomorphism contract compares (measured: `tests/test_ingest_mode.py`
    #: `TestModeIsomorphism`, "node sets diverge"). The alias of an identity the
    #: graph already answers to is its OWN url, which is already there, so the
    #: append becomes a no-op instead of junk.
    alias: str = ""


def resolve_source(g, url: str, *, canonical_only: bool = False) -> SourceKey:
    """S0b: the canonical ``(id, url, alias)`` of the :Source ``url`` identifies.

    This is the public door: :func:`_resolve_source` is the resolution, and this
    adds the ONE rule about SPELLINGS that every caller must share — an identity
    is not an alias (see :attr:`SourceKey.alias`), so a caller that names a node
    by its canonical ``id`` does not get that id recorded as a url spelling.
    """
    return _with_alias(_resolve_source(g, url, canonical_only=canonical_only), url)


def _with_alias(key: SourceKey, raw: str) -> SourceKey:
    """Stamp the alias half of a resolved :class:`SourceKey`.

    ``raw`` is what the caller named the node by. When it IS the identity, the
    node's own ``url`` is the alias instead (already present in ``urlAliases``,
    so the writers' append is a no-op rather than junk). Every other value is
    kept verbatim — the raw spelling is what S0a/S0b exists to preserve.
    """
    alias = key.url if (isinstance(raw, str) and raw and raw == key.id) else raw
    return SourceKey(id=key.id, url=key.url, exists=key.exists, alias=alias)


def _resolve_source(g, url: str, *, canonical_only: bool = False) -> SourceKey:
    """The resolution itself — the canonical ``(id, url)`` of the :Source that
    ``url`` identifies, adopting/healing the node on the way.

    This is the ONE implementation of the resolution.
    :func:`resolve_source_key` returns its ``url`` (every by-url reader keeps
    working), :func:`resolve_source_id` its ``id`` (every by-id writer keys on
    it), and a writer that needs BOTH -- the MERGE key and the lookup property
    it must keep readable -- reads this.

    ``g`` is a projection graph handle. Behaviour:

    1. **Resolve fast path** -- an already-canonical node for this identity is
       returned directly (1 query; the common case after first registration).
       A node whose ``id`` is absent (minted by a pre-#15735 stub writer, or
       read out of a pre-#15735 journal) is HEALED here to the node's own
       ``url`` via :func:`_heal_source_id` (preserving pre-#15735 id parity with
       the record), so the caller's ``MERGE {id: ...}`` lands on it instead of
       minting a second node beside it.
    2. **Adopt-on-touch** a pre-canonical node (``canonicalUrl IS NULL``) stored
       under the inbound raw url *or under the canonical spelling itself* -- the
       guard is unconditional, because a node registered canonically before this
       feature has the canonical string as its ``url`` and would otherwise be
       invisible to step 3 and duplicated by a later variant. Adoption is
       idempotent: the ``canonicalUrl IS NULL`` predicate makes the re-run a
       no-op. It stamps the canonical ``id`` in the same statement.
    3. **Resolve** an already-registered node whose ``canonicalUrl`` equals this
       url's canonical form and return ITS url (deterministic: lowest url on
       ties -- the ``COLLATE "C"`` parity ``record_projection`` mirrors).
    4. Otherwise return the ``(deterministic id, raw url)`` pair -- the caller
       MERGEs one node under a key it and a replay both agree on, and writes the
       url it was handed (canonicalising it is its own job, and `_upsert_source`
       stamps `canonicalUrl` from `normalize_source_url`).

    It never writes anything but ``canonicalUrl`` / ``urlAliases`` / a missing
    ``id``. A legacy node stored under an entirely unrelated spelling (e.g. a
    tracking-param variant of a *different* raw) is adopted by the corpus
    backfill (``tools/source_dedup_report.py --backfill``).
    """
    canonical = normalize_source_url(url)
    derived = deterministic_source_id(url)
    if not canonical:
        return SourceKey(id=derived, url=url)
    from tortoise.allowance_gate import has_cache_fold_denial
    _cache_denied = has_cache_fold_denial()
    rows = g.query(
        "MATCH (s:Source {canonicalUrl: $cu}) RETURN s.id, s.url "
        "ORDER BY s.url LIMIT 1",
        params={"cu": canonical},
    ).result_set
    if rows and rows[0] and rows[0][1]:
        found_id, found_url = rows[0][0], rows[0][1]
        if found_id:
            return SourceKey(id=found_id, url=found_url, exists=True)
        if _cache_denied:
            return SourceKey(id=found_url or derived, url=found_url, exists=True)
        healed = _heal_source_id(g, found_url)
        return SourceKey(id=healed or derived, url=found_url, exists=True)
    if canonical_only:
        # A registered owner survives in recovery metadata. On a cache
        # miss, leave the unregistered URL alone for the caller to rehydrate.
        return SourceKey(id=derived, url=url)
    if not _cache_denied:
        for candidate in ([url, canonical] if canonical != url else [url]):
            # Section 17.1 LANE (#9206): DERIVED-RECOMPUTE, DECLARED. This is a write
            # at the projection's write handle, and it appends NO record -- because
            # the value is not remembered, it is RE-DERIVED: `canonicalUrl` is
            # `normalize_source_url(url)`, a pure function of the MERGE key, and the
            # replay lane re-stamps both fields itself when it mints or folds the
            # Source (`_mint_source_stub` / `_upsert_source`), which is what
            # `tests/test_source_rematerialisation_5024.py` pins. #15702 slice 2: the
            # SAME statement stamps a missing canonical `id` with the node's OWN url
            # -- the value a pre-#15735 record already carries for it -- so adoption
            # and healing are ONE write, declared once, and both heal arms agree.
            from tortoise.projection import _derived_recompute_write_scope
            with _derived_recompute_write_scope(
                    f"source_identity.resolve_source_key:{candidate}"):
                g.query(
                    "MATCH (s:Source {url: $u}) WHERE s.canonicalUrl IS NULL "
                    "SET s.canonicalUrl = $cu, "
                    "    s.urlAliases = CASE WHEN $u IN coalesce(s.urlAliases, []) "
                    "        THEN s.urlAliases "
                    "        ELSE coalesce(s.urlAliases, []) + [$u] END, "
                    # ⛔ #15735 — the heal value is the node's OWN url, the same one
                    # `_heal_source_id` stamps. An earlier cut used the derivation
                    # here, which gave one identity TWO ids depending on whether its
                    # `canonicalUrl` happened to be set — and live ≠ replay for the
                    # pre-canonical population (measured).
                    "    s.id = coalesce(s.id, $u) "
                    # Keep an existing recovery record in sync with adoption. A
                    # later eviction must not reopen the choice of URL owner.
                    "WITH s MATCH (p:Meta {key:'skos:Source:' + s.id}) "
                    "WHERE p.sourceUrl = s.url SET p.sourceCanonicalUrl = $cu",
                    params={"u": candidate, "cu": canonical},
                )
        rows = g.query(
            "MATCH (s:Source {canonicalUrl: $cu}) RETURN s.id, s.url "
            "ORDER BY s.url LIMIT 1",
            params={"cu": canonical},
        ).result_set
        if rows and rows[0] and rows[0][1]:
            found_id, found_url = rows[0][0], rows[0][1]
            if found_id:
                return SourceKey(id=found_id, url=found_url, exists=True)
            healed = _heal_source_id(g, found_url)
            return SourceKey(id=healed or derived, url=found_url, exists=True)
    # ⛔ #15702 slice 2 — the caller may be holding the node's canonical ID
    # rather than its url, and an id addresses the node just as directly: the
    # bundle pipeline resolves a `sources[]` ref to the created record's `id`
    # and hands it to `_link_source`, which is a url-shaped parameter. Without
    # this arm that call MINTED a second `:Source` named after the id. It runs
    # on the MISS path only — an already-registered identity returned above —
    # so the common write pays nothing for it.
    rows = g.query(
        "MATCH (s:Source {id: $u}) RETURN s.id, s.url LIMIT 1",
        params={"u": url},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return SourceKey(id=rows[0][0], url=rows[0][1] or url, exists=True)
    return SourceKey(id=derived, url=url)


def _heal_source_id(g, url: str) -> str | None:
    """Stamp the identity on the ONE node stored under ``url``, if it carries
    none.

    Split out of :func:`resolve_source` so the heal is ONE statement with one
    reason, and so the caller RE-READS the id it just wrote rather than assuming
    the write landed.

    ⛔ IT MATCHES ``url``, NEVER ``canonicalUrl``, AND THAT IS A CORRECTNESS
    FIX (review, #15735). Several id-less nodes may share one canonical form —
    that is exactly the pre-``#5012`` duplicate population ``resolve_source``'s
    own tie-break ("lowest url on ties") exists for. A `SET` over the canonical
    form stamped ONE id on ALL of them, i.e. it MINTED the duplicate-identity
    shape `_require_unique_id` then refuses every edge to. The heal now touches
    only the node the resolver SELECTED, so the tie population keeps its
    distinctness and stays for the dedup backfill to decide.

    ⛔ THE VALUE IS THE NODE'S OWN ``url``, NOT THE DETERMINISTIC DERIVATION, and
    that is the other half of the same fix. A pre-#15735 journal line already
    NAMES its source's identity — `SourceCreated` stamped `id = <source key>`,
    and the source key was the url — so healing such a node to `src_<sha>` made
    live and replay disagree about which node they were talking about, and a
    `rebuild_all` silently re-keyed it (measured: live `src_c1808e…`, replay
    `session:legacy-1`). Healing to the url reproduces exactly the id the record
    carries, which is what makes this a SHAPE SWAP rather than a key move.
    The derivation stays where it belongs: on an identity that names no node and
    no record at all (`_mint_source_stub`), where nothing can disagree with it.
    """
    from tortoise.projection import _derived_recompute_write_scope
    with _derived_recompute_write_scope(
            f"source_identity._heal_source_id:{url}"):
        g.query(
            "MATCH (s:Source {url: $u}) WHERE s.id IS NULL SET s.id = $u",
            params={"u": url},
        )
    rows = g.query(
        "MATCH (s:Source {url: $u}) RETURN s.id", params={"u": url},
    ).result_set
    return rows[0][0] if rows and rows[0] else None


def resolve_source_id(g, url: str) -> str:
    """S0b: the canonical ``id`` of the :Source ``url`` identifies.

    The WRITE side of the resolver -- every `:Source` MERGE keys on this value
    (#15702 slice 2). For an identity that names no node yet it returns the
    DETERMINISTIC id, so "create" and "replay the record that created it"
    derive the same key.
    """
    return resolve_source(g, url).id


def resolve_source_key(g, url: str) -> str:
    """S0b lookup resolver: the canonical ``url`` key of the :Source ``url`` names.

    The ``url`` is a LOOKUP key, not an identity (#15702 slice 2). The identity
    is :func:`resolve_source_id`'s value; this shim exists for the readers that
    still address a Source by the spelling it is stored under (and for the
    record's url tie-break parity), and is ``resolve_source(g, url).url``.

    Kept under its own name so the by-url call sites (live readers, journal
    keys, the ``#5012`` tie-break mirror in ``record_projection``) do not have to
    change shape in a slice that is about identity.
    """
    return resolve_source(g, url).url
