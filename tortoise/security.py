"""Shared security primitives for Tortoise (#329).

Stdlib-only by design — no imports from ``tortoise`` — so any module may import
these helpers without creating import cycles. This is the single home for the
genuinely shared security semantics: Cypher identifier validation (filter keys,
relationship types, entity types), path containment (base-dir confinement),
error redaction, credential redaction for persisted content
(``redact_secrets`` / ``CREDENTIAL_KINDS``, #4911), the outbound-address
policy (``is_global_address`` / ``resolve_webhook_addresses`` /
``validate_webhook_url`` — one home for the webhook SSRF rule, shared by
registration and connect time, #8103), and redaction for PUBLIC sinks
(``redact_for_publication``, #3293).

Derivation note (rel-type allowlist): KNOWN_REL_TYPES is derived from the
codebase edge-type inventory (``grep -rhoE '\\-\\[:[A-Za-z_]+' tortoise/``)
unioned with the documented structural predicates (``edges.valid_predicates``),
the ``supersede_point`` structural_rels list, and the ``_create_edges`` op-type
map. A drift test (tests/test_security.py::test_known_rel_types_superset_of_inventory)
re-derives the inventory and asserts the allowlist still covers it, so the list
cannot silently go stale when a new edge type is added.
"""
from __future__ import annotations

import ast
import ipaddress
import json
import os
import re
import socket
from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

# ── Filter keys (sdk.query / sdk.paginated_query) ─────────────────────────

# Reserved parameter names that sdk.query/paginated_query generate internally.
# ``kind`` (single-kind branch), ``kind_0..kind_{n-1}`` (expanded-kind branch
# placeholders from _read_filter_kinds, #11679), and ``skip``/``limit``
# (paginated_query).
# A filter key colliding with any of these would silently override the
# auto-generated parameter and corrupt the WHERE clause — reject by design.
_RESERVED_FILTER_KEYS = frozenset({"kind", "skip", "limit"})
_RESERVED_KIND_PREFIX = re.compile(r"^kind_\d+$")
_FILTER_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_filter_key(key: str) -> str:
    """Validate a property filter key for sdk.query/paginated_query.

    ASCII identifier only (``^[A-Za-z_][A-Za-z0-9_]*$``) — the value is always
    parameterized so only the KEY is interpolated into Cypher (backtick-wrapped).
    Unicode alphanumerics (e.g. ``é``, ``中``) are rejected: they pass the old
    ``str.isalnum()`` check but break Cypher parameter syntax per-query and are
    never used as property names in this codebase (Spanish content lives in
    property VALUES, which are parameterized and unaffected).

    Reserved keys (``kind``, ``skip``, ``limit``, ``kind_<n>``) are rejected:
    they collide with auto-generated parameter names. Accepted tradeoff: a
    tenant property literally named ``kind_1`` can no longer be used as a filter
    key — rename the property (documented, tested).

    Returns the key (for chaining). Raises ValueError otherwise.
    """
    if not isinstance(key, str) or not _FILTER_KEY_RE.match(key):
        raise ValueError(
            f"Invalid filter key: {key!r}. Filter keys must be ASCII identifiers "
            f"matching [A-Za-z_][A-Za-z0-9_]* (alphanumeric + underscore)."
        )
    if key in _RESERVED_FILTER_KEYS or _RESERVED_KIND_PREFIX.match(key):
        raise ValueError(
            f"Reserved filter key: {key!r}. This name collides with internal "
            f"query parameters (kind, skip, limit, kind_<n>). Rename the property."
        )
    return key


# ── Relationship types (sdk.traverse — deleted by #4282 — / supersede_point) ─

# Derived from the codebase edge-type inventory + documented predicates. See
# module docstring for the derivation + drift test.
KNOWN_REL_TYPES: frozenset[str] = frozenset({
    # Epistemic operators
    "IMPL", "NAND",
    # Composition / supersession / provenance
    "hasPart", "CORRECTS", "SUPERSEDES", "supersedes", "extractedFrom",
    "references", "wasDerivedFrom", "INPUT", "TAGGED", "mitigated_by",
    "mitigates", "resolves",
    # about* edges (ontology v3.1 §3.2)
    "aboutSubject", "aboutObject", "aboutEvent", "aboutPoint",
    "aboutDocument", "aboutAction", "aboutSource",
    # Structural (edges.valid_predicates + legacy)
    # ⛔ `uses` is a LEGACY-JOURNAL tolerance only (#15674): it is NOT in
    # `_VALID_EDGE_PREDICATES` and no live writer emits it — `uses` is an alias
    # of `access(read)` (owner decision 2026-12-10) and every write door
    # normalises it to `access`. It stays here so a pre-alias journal record
    # naming `uses` never fails the allowlist in any consumer that validates it;
    # the replay legs normalise `uses` → `access` (`_replay_created_edge` ahead
    # of validation, and `cache_projection.relation_from_row`), so a rebuilt
    # graph carries no `:uses` edge.
    "performs", "produces", "uses", "authoredBy", "ownedBy", "managedBy",
    "hasMember", "holdsRole", "memberOf", "reportsTo", "participatesIn",
    "related", "dependsOn",
    # Legacy/direct read-tolerance predicates (#16875, #16876): matched literally
    # in read paths (`planning_cycles.py` `-[:partOf]->`,
    # `decide_wiring.py` `-[:approvedBy|waivedBy]-`) but deliberately NOT in
    # `_VALID_EDGE_PREDICATES` — canonical writes stay `hasPart` and
    # unidirectional `IMPL {label: "approvedBy"}` (docs/ONTOLOGY.md).
    "partOf", "approvedBy", "waivedBy",
    # #15642 (owner ruling 2026-12-09): the operating-model relations, added to
    # `_VALID_EDGE_PREDICATES` in the same change. This row is the OTHER half of
    # that pair, and `tests/test_security.py`
    # ::test_known_rel_types_covers_the_writable_structural_vocabulary is what
    # holds them together: the structural mint interpolates its type, so the
    # inventory scan above cannot see it, and a missing row means live write
    # succeeds while `rebuild_all` RAISES on the journal carrying the edge.
    "realises", "serves", "access",
    # #15147 S4: the decision menu (`(entity)-[:consideredIn]->(:Event)`).
    # ⛔ THIS ROW IS LOAD-BEARING AND IS NOT CAUGHT BY THE INVENTORY SCAN BELOW.
    # The scan greps literal `-[:TYPE]` spellings, and `create_edge` interpolates
    # its type (`MERGE (s)-[:{predicate}]->(t)`), so a predicate added to
    # `edges._VALID_EDGE_PREDICATES` and NOT here is invisible to it — while the
    # replay fold calls this validator (`projection._replay_created_edge` →
    # `validate_rel_type(etype)`), so the live write succeeds and `rebuild_all`
    # RAISES on the journal it is supposed to restore. Measured here before the
    # row was added. `tests/test_security.py` now asserts the writable set is a
    # SUBSET of this allowlist, which is the half the inventory scan cannot see.
    "consideredIn",
    # #15195: the decision SELECTION. Must be here or it is live-only: the live
    # write would succeed and `rebuild_all` would RAISE on the journal it is
    # supposed to restore (the shape this list's comment above records).
    "selectedIn",
    # #17200: the neutral structural test-target relation. Writable by the
    # structural mint and carried by DirectEdgeCreated, so replay validates it.
    "tests",
    # Organisational / registry / session
    "BELONGS_TO", "FOR_TEAM", "CONTAINS", "SUPPORTS",
    "INFORMED_BY", "PRODUCES",
    # Onboarding state machine (#2001 W5): OnboardingState → OnboardingStep
    "COMPLETED_STEP",
    # Unified SKOS taxonomy (#15781, #15705 Phase 1 & Phase 3)
    "BROADER", "RELATED", "EXACT_MATCH",
    "HAS_KIND", "HAS_GENRE",
})


def validate_rel_type(rel_type: str) -> str:
    """Validate a relationship type before it is interpolated into Cypher.

    The relationship type appears in the query STRUCTURE (``-[:TYPE]->``) where
    parameterization is impossible — it MUST be allowlisted. Prevents Cypher
    injection via relationship_type (`sdk.traverse`, deleted by #4282) and
    edge-type interpolation (supersede_point transfer).

    Case-sensitive: ``"IMPL "``/``"impl"`` are rejected (the Cypher type token
    must match the stored edge type exactly).

    Returns the rel_type (for chaining). Raises ValueError otherwise.
    """
    if not isinstance(rel_type, str) or rel_type not in KNOWN_REL_TYPES:
        raise ValueError(
            f"Invalid relationship type: {rel_type!r}. Must be one of the known "
            f"edge types: {sorted(KNOWN_REL_TYPES)}."
        )
    return rel_type


# ── Entity types (search_engine runners) ───────────────────────────────────

VALID_ENTITY_TYPES: frozenset[str] = frozenset({
    "point", "event", "subject", "document", "object", "operator", "source",
})


def validate_entity_type(entity_type: str) -> str:
    """Validate entity_type before its capitalized form is used as a Cypher label.

    ``run_fts_query``/``run_vector_query``/``run_structural_query`` interpolate
    ``entity_type.capitalize()`` as a graph label — the label is query STRUCTURE
    and must be allowlisted (defense-in-depth: the SDK already validates, but the
    module-level runners are public).

    Case-sensitive and whitespace-strict: ``"Point"``, ``"point "``, ``"POINT"``
    are all rejected.

    Returns entity_type. Raises ValueError otherwise.
    """
    if not isinstance(entity_type, str) or entity_type not in VALID_ENTITY_TYPES:
        raise ValueError(
            f"Invalid entity_type: {entity_type!r}. Must be one of "
            f"{sorted(VALID_ENTITY_TYPES)}."
        )
    return entity_type


# ── entity_type → graph label (the Cypher label a query leg serves) ────────
#
# The label IS query structure (see ``validate_entity_type``), so the mapping
# belongs beside the vocabulary rather than inside whichever leg happens to
# interpolate it. Two exceptions to the naive ``capitalize()``:
#
#   * ``document`` → ``:Source`` (D10, ONTOLOGY v3.15 §4.4). A document IS a
#     Source node — there is no ``:Document`` label, so the vector leg reads
#     the Source label while the caller-facing ``entity_type`` stays
#     ``"document"``.
#   * ``operator`` → ``:Point`` (#172). Operators are Points with
#     ``is_operator=true``, consistent with ``run_structural_query``.
#
# #5407: ``run_fts_query`` does NOT route through this mapping — it has its own
# operator branch (``MATCH (n:Point) WHERE n.is_operator = true``) and emits the
# same ``Point`` label, so there is no label divergence for ``operator`` today.
# Migrating all three query legs onto this mapping is #5407's scope.
ENTITY_TYPE_LABELS: dict[str, str] = {
    "point": "Point",
    "event": "Event",
    "subject": "Subject",
    "document": "Source",
    "object": "Object",
    "operator": "Point",
    "source": "Source",
}


def entity_label(entity_type: str) -> str:
    """The graph label a query leg serves for ``entity_type``.

    Reproduces, verbatim, the derivation ``run_vector_query`` used before
    #4997 — including its behaviour on inputs outside the vocabulary:

    * a valid ``entity_type`` → the declared label;
    * an unknown ``str`` → ``<Capitalized>`` (the historical fallback);
    * a non-``str`` → ``AttributeError`` from ``.capitalize()``, exactly the
      exception type callers observed before this function existed (a bare
      ``ENTITY_TYPE_LABELS.get(...)`` would instead raise ``TypeError`` for an
      unhashable input, silently changing the failure mode).

    ``entity_type`` is deliberately NOT validated here:
    ``validate_entity_type`` is the enforcement point, called at the ENTRY of
    each module-level runner (``run_fts_query``/``run_vector_query``/
    ``run_structural_query``, #5404). This function is a *translation*, so it
    keeps the historical derivation — including the unknown-``str`` fallback —
    for a direct caller, but no public graph entry point can reach that
    fallback with an unvalidated value.
    """
    if isinstance(entity_type, str):
        label = ENTITY_TYPE_LABELS.get(entity_type)
        if label is not None:
            return label
    # Unrecognised or non-str → the legacy derivation, verbatim.
    return entity_type.capitalize()


# ── Document id validation (event-mint Document branch) ────────────────────

# ULIDs: canonical timestamp-hex + crockford uuid12 (see sdk._is_ulid).
# Operator basenames: file stems from `tortoise ingest docs/foo.md` etc. —
# leading ._- allowed, non-ASCII letters allowed (e.g. résumé.md).
# REJECTED: path separators, "..", NUL/control chars, >255 chars.
_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DOC_ID_MAX = 255


def validate_document_id(doc_id: str) -> str:
    """Validate a document id minted from tenant/event input (D10: the id is the
    ``url`` of a document ``:Source``; there is no ``:Document`` node).

    Accepts ULIDs and operator file basenames (leading ``._-``, non-ASCII).
    Rejects anything that could resolve to a host path (``/``, ``\\``, ``..``,
    control characters, >255 chars). This bounds the write-side of the
    sourcePath/d.id file-read chain: the READ side (resolve_under_base) remains
    the security boundary and fails closed regardless.

    Returns doc_id. Raises ValueError otherwise.
    """
    if not isinstance(doc_id, str) or not doc_id:
        raise ValueError(f"Invalid document id: {doc_id!r} — must be a non-empty string.")
    if len(doc_id) > _DOC_ID_MAX:
        raise ValueError(f"Invalid document id: {doc_id!r} — longer than {_DOC_ID_MAX} chars.")
    if "/" in doc_id or "\\" in doc_id:
        raise ValueError(f"Invalid document id: {doc_id!r} — path separators are not allowed.")
    if doc_id in ("..", ".") or doc_id.startswith("../") or doc_id.startswith("..\\"):
        raise ValueError(f"Invalid document id: {doc_id!r} — path traversal not allowed.")
    if _CTRL_CHARS.search(doc_id):
        raise ValueError(f"Invalid document id: {doc_id!r} — control characters are not allowed.")
    return doc_id


# ── Path containment (base-dir confinement) ────────────────────────────────

def resolve_under_base(candidate: str, base: str | None,
                      *, allow_base: bool = False) -> Path | None:
    """Resolve ``candidate`` strictly under ``base`` (symlink-safe).

    Returns the resolved absolute Path ONLY if the realpath of the candidate is
    strictly inside the realpath of the base. Returns None otherwise (the caller
    must SKIP, never fall through to reading the path).

    Hardening rules (OWASP path-traversal cheat sheet):
    - ``realpath()`` on BOTH candidate and base before comparison — a symlink
      pointing outside the base (or a parent-dir symlink) resolves outside and
      is rejected. A lexical prefix check alone is bypassable.
    - ``..`` components, absolute-outside-base, and relative paths that escape
      the base when resolved against the caller's CWD are rejected.
    - ``candidate == base`` itself is rejected (#15262): ``relative_to`` succeeds
      for equality, so the base used to pass a function documented as
      "strictly inside". Latent rather than live — ``batch_ingest``'s
      ``_discard_staged`` is the one destructive consumer (it unlinks every
      CHILD of the resolved directory, then ``rmdir``s it) and
      ``BatchCoordinator.submit`` already rejects ``""``/``"."`` — but the guard
      must match its contract, not depend on a caller's validation.
    - base=None (env unset) → fail-closed: returns None (nothing is provably
      under an unset base). Callers log a one-time hint to set the env var.

    Known residual: TOCTOU — the file could be swapped after realpath resolves.
    Accepted (operator/CLI context, documented); the read happens on the
    resolved path returned here.

    ``allow_base=True`` admits ``candidate == base``. It exists for ONE caller —
    ``ingest_dir_is_safe``, a READ-only guard where walking the base cannot
    escape it — and a DESTRUCTIVE consumer must never pass it: the strict form
    is the default precisely because that is the guarantee a delete/unlink
    path needs.
    """
    if not isinstance(candidate, str) or not candidate:
        return None
    if base is None or not isinstance(base, str) or not base:
        return None  # fail-closed: no base configured
    try:
        base_path = Path(base).resolve(strict=False)
        cand_path = Path(candidate).expanduser().resolve(strict=False)
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        # strict-under-base: candidate must be a proper descendant
        if cand_path == base_path and not allow_base:
            # ``relative_to`` succeeds for equality, so the base itself used to
            # pass — the opposite of "strictly inside" (#15262).
            return None
        cand_path.relative_to(base_path)
    except ValueError:
        return None
    return cand_path


def ingest_dir_is_safe(directory: str, base: str | None) -> bool:
    """Validate an ingest directory against the base-dir policy.

    Returns True if the directory is safe to walk. Rules:
    - Must be a non-empty string.
    - Must be absolute (relative directories are rejected — CWD-dependent).
    - Must not contain ``..`` components.
    - If base is set: must resolve under base, and the base ITSELF is accepted
      (#15262). This is a READ-only guard — walking the base directory cannot
      escape it — and ``TORTOISE_INGEST_BASE_DIR/X`` + ``ingest_corpus(X)`` is
      the most natural way to use the env var, so refusing equality here would
      be a user-facing regression. The STRICT form (equality refused) is
      ``resolve_under_base``'s own contract, and it is the one every
      DESTRUCTIVE consumer reads.
    - If base is unset: absolute + no ``..`` is accepted (operator/CLI context;
      the caller is stdio/CLI-gated, not tenant-reachable).
    """
    if not isinstance(directory, str) or not directory:
        return False
    if not os.path.isabs(directory):
        return False
    parts = Path(directory).parts
    if ".." in parts:
        return False
    # #15262: `allow_base=True` — the base ITSELF is walkable here. It is the
    # natural use of the env var (``TORTOISE_INGEST_BASE_DIR=X`` + ingest X) and
    # this guard is READ-only. `resolve_under_base` is otherwise STRICT (equality
    # refused) because the destructive consumers need that; the flag is the one
    # seam between the two, not a second copy of the resolution rules.
    return base is None or resolve_under_base(
        directory, base, allow_base=True) is not None


# ── Error redaction ────────────────────────────────────────────────────────

# Patterns that commonly appear in exception messages and leak internals.
_REDACT_PATTERNS = [
    (re.compile(r"://[^@\s]*@"), "://***@"),          # credentials in URIs
    (re.compile(r"(?<=/)[\w.-]+\.(?:db|jsonl|log|yaml|yml)(?=[\"'\s,)])"), "***"),  # file paths
    (re.compile(r"/[A-Za-z0-9_./-]+/(?:tortoise|data|tmp)[A-Za-z0-9_./-]*"), "/***"),
]

#: The credential-bearing half of ``_REDACT_PATTERNS`` — the URI-userinfo rule.
#: The other entries intern filesystem PATHS, which a public DR body must NOT
#: do: ``backup_key`` is itself a path and triage depends on reading it in full
#: (#3293 review). ``redact_for_publication(..., redact_paths=False)`` uses this
#: subset so credential SHAPES are still scrubbed while the path is preserved.
_REDACT_CREDENTIAL_PATTERNS = _REDACT_PATTERNS[:1]


def _redact_message(e: BaseException) -> str:
    """Pattern-redacted ``str(e)``, WITHOUT the 200-char cap.

    Split out of :func:`redact_error` so a caller that must scrub its own
    literals (``session_indexer._redact_exc``) can do so BEFORE truncation.
    Scrubbing an already-cut string can only match a WHOLE secret, so a
    credential straddling the cut survives as a fragment (#3067).
    """
    msg = str(e) or e.__class__.__name__
    for pattern, repl in _REDACT_PATTERNS:
        msg = pattern.sub(repl, msg)
    return msg


def redact_error(e: BaseException) -> str:
    """Return a safe, generic error string for a caught exception.

    Returns the exception class name + a redacted message (credentials, common
    file paths, host:port stripped). Never includes full Cypher, query text, or
    tracebacks. Used by analyze()'s error path so tenants never see DB/query
    internals.
    """
    return f"{e.__class__.__name__}: {_redact_message(e)[:200]}"


_SCRUB_LOG_MIN_LEN = 3


def scrub_log_text(text: object, *secrets: object, limit: int = 200) -> str:
    """Log-safe text: credential shapes redacted AND user prose removed (#16917).

    A caught exception can quote the value it rejected (a Postgres error naming
    the bound parameter, a parser naming the token it failed on), so a log line
    that interpolates it can carry the user's query or answer. Any caller-named
    secret (a query, an answer, extracted prose) of at least three characters is
    replaced with ``[redacted]`` before the credential-pattern pass; short values
    are skipped because a one- or two-char string would rewrite ordinary prose.
    """
    out = "" if text is None else str(text)
    for secret in secrets:
        if not isinstance(secret, str):
            continue
        value = secret.strip()
        if len(value) >= _SCRUB_LOG_MIN_LEN:
            out = out.replace(value, "[redacted]")
    for pattern, repl in _REDACT_CREDENTIAL_PATTERNS:
        out = pattern.sub(repl, out)
    return out[:limit]


def scrub_error_for_log(e: BaseException, *secrets: object,
                        limit: int = 200) -> str:
    """``<Class>: <scrubbed message>`` — the log form of a caught exception."""
    return f"{e.__class__.__name__}: {scrub_log_text(e, *secrets, limit=limit)}"


# ── Literal-secret scrubbing (out-of-band operators, #16025) ───────────────
#
# A CREDENTIAL is one thing the anchored tables above can recognise by SHAPE.
# A LITERAL SECRET is a value an operator's credential list happens to hold, and
# the shapes above cannot see it: a Telegram bot token looks like
# ``<digits>:<alnum-_>``, an R2 secret key looks like base64, and a
# comma-joined ``BILLING_NOTIFY_TO`` is just addresses. So a public sink (a
# GitHub Actions log — this repository is PUBLIC) needs the VALUES, named by
# their env var, scrubbed literally. That is a different control from
# ``redact_secrets`` and it is deliberately kept separate:
#
#   * ``redact_secrets`` is a RECEIPT-producing control for persisted content
#     (counts recorded on the Session). Its table is anchored to vendor shapes
#     and must stay that way, or it starts eating prose (#4911).
#   * this is a last-line scrub over text about to leave the process, where the
#     caller knows WHICH credentials are in play. No counts: it is not a record.

#: Shortest value scrubbed literally. Below this a value is indistinguishable
#: from prose — the tests (and the environment) of a scrubbed caller routinely
#: hold 1-2 char values (``"t"``, ``"c"`` for a token/chat id), and replacing
#: those would corrupt every sentence that happens to contain the letter.
_MIN_SCRUB_LEN = 3

#: The bot-token SEGMENT of a Telegram Bot API URL (``/bot<token>/sendMessage``).
#: Bounded by two slashes so it can never eat the rest of a path, and it matches
#: an already-emitted ``/bot[redacted]/`` marker, so the rule is idempotent.
_TELEGRAM_BOT_PATH = re.compile(r"/bot[^/\s]+/")


def redact_env_secrets(text: str, env_names: Iterable[str],
                       env: Mapping[str, str] | None = None) -> str:
    """Scrub the literal VALUES of the named env vars out of ``text``.

    Longest-first replacement (``"ab"`` before ``"a"``) so a value that is a
    prefix of another cannot leave a tail in cleartext, and values shorter than
    :data:`_MIN_SCRUB_LEN` are ignored — a 1-2 char test value such as ``"t"``
    would otherwise rewrite every occurrence of that letter.

    ``env`` defaults to ``os.environ``; passing a mapping lets a caller scrub a
    value that is DERIVED from an env var (``BILLING_NOTIFY_TO`` split into
    individual addresses) under its own synthetic name, without mutating the
    process environment.

    Composed with the controls that already exist, in the order the module
    documents: credential SHAPES first via ``_REDACT_CREDENTIAL_PATTERNS``, then
    the anchored vendor table (``redact_secrets``). Both are idempotent, so
    re-scrubbing a retried body cannot compound.
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not text:
        return text
    source: Mapping[str, str] = os.environ if env is None else env
    literals: set[str] = set()
    for name in env_names:
        raw = source.get(name)
        if not raw:
            continue
        for candidate in (raw, raw.strip()):
            if len(candidate) >= _MIN_SCRUB_LEN:
                literals.add(candidate)
    out = text
    for value in sorted(literals, key=len, reverse=True):
        out = out.replace(value, "[redacted]")
    out = _TELEGRAM_BOT_PATH.sub("/bot[redacted]/", out)
    for pattern, repl in _REDACT_CREDENTIAL_PATTERNS:
        out = pattern.sub(repl, out)
    redacted, _counts = redact_secrets(out)
    return redacted


def redact_error_with_env(e: BaseException, env_names: Iterable[str],
                          env: Mapping[str, str] | None = None) -> str:
    """``class name: redacted message`` with the named env VALUES scrubbed too.

    The full :func:`_redact_message` runs FIRST — before any truncation — so the
    path/credential-shape rules still apply and a secret straddling the 200-char
    cut cannot survive as a fragment (#3067); the literal-env and anchored
    tables are applied to the whole message, and the cap is last.
    """
    msg = redact_env_secrets(_redact_message(e), env_names, env)
    msg = _TELEGRAM_BOT_PATH.sub("/bot[redacted]/", msg)
    return f"{e.__class__.__name__}: {msg[:200]}"


# ── Credential redaction (capture write path, #4911) ───────────────────────
#
# Purpose-built for PERSISTENCE, not for logs. The capture path stores turn text
# into the hosted multi-tenant graph, where MCP/SDK readers and the extractor
# can reach it, so a credential pasted into a session must not survive the
# write. Deliberately NOT a reuse of the neighbours:
#
#   * ``redact_error`` above — formats an exception message for a CALLER; its
#     replacements (``***``) destroy the text and its output is capped at 200
#     chars, which for a turn (up to 5,000 chars) would be silent truncation.
#   * ``billing._scrub_secrets`` — Stripe-only, ``***``, and also caps at 200
#     chars. Error bodies, not stored content.
#   * ``tools/build_window_transcript.py::_SECRET_PATTERNS`` — the oldest of the
#     three, a BEST-EFFORT guard (SEC review, PR #1259) over transcripts that
#     may be committed to a public repo. It is NOT consolidated here: this
#     table is anchored to the vendor shapes + body classes in the gitleaks
#     default ruleset (e.g. the AWS body is ``[A-Z2-7]{16}``, gitleaks' own),
#     which is deliberately tighter than that table's ``[0-9A-Z]{16}``. Folding
#     the two together is a separate call with its own blast radius.
#
# Rules the table follows:
#
#   * **Anchored shape only.** Every pattern pins a vendor-shaped token prefix
#     and an exact body class — never a substring match, and never a
#     context-anchored ``key=…`` heuristic. Measured basis (#4911): a naive
#     ``CONTAINS 'sk-'`` census over the production graph returned 193 nodes and
#     EVERY one was prose (``risk-``, ``disk-``, ``task-``). The negative
#     lookbehind on ``sk-`` is what makes it safe — the token must begin at a
#     character that is not part of another token, so ``disk-…`` cannot match.
#
#     Three rule families are deliberately NOT pure vendor-shape matches, and
#     the count matters because a maintainer extending the table by "shapes
#     only" would not see them:
#
#       * **Keyword-anchored, value-shape-less.** The AWS *secret* access key
#         is 40 chars of base64 with no vendor prefix, so matching it bare
#         would redact prose — it is anchored on the literal
#         ``aws_secret_access_key`` name (quoted or bare) instead. The same
#         contextual-anchor family covers the two ``bearer_token`` rules,
#         anchored on the ``Authorization: Bearer`` header name / a bare
#         ``bearer`` keyword; each keeps its anchor text in the output, so the
#         record stays diagnostic. The AWS pair's ID half is covered by a
#         vendor shape. Plain-text passwords (#17334) likewise require
#         an explicit assignment or a constrained “password is” phrase.
#         ⛔ The BARE ``bearer`` form is NOT value-shape-less — its body carries
#         a credential-shape gate, because "any 24+ char space-free span" is not
#         credential-shaped (#5471): it redacted hyphen/underscore-joined
#         lowercase identifiers (``authentication-middleware-component-v2``),
#         destroying captured text and inflating ``capture_redactions``.
#       * **SCHEME-anchored.** ``connection_url`` (#5326) anchors on a CLOSED
#         allow-list of URL scheme NAMES (``postgres``, ``redis``, ``docker``,
#         ``https``, … — ``_CONNECTION_URL_SCHEMES``), then on the URL grammar:
#         a ``:``-separated password in the userinfo and a host-SHAPED host.
#         The anchor is a literal NAME, exactly as in the family above; the
#         name is simply the scheme rather than a parameter or header. It is
#         also the ONLY rule whose match REPLACES a sub-span of the URL rather
#         than the whole match (the port, path, query and fragment stay), so the
#         stored record keeps its shape.
#
#     Everything else is anchored on a vendor-shaped prefix, and a
#     structural/entropy guess (a gitleaks-style generic-api-key rule) is
#     deliberately NOT shipped — see the note below ``google_api_key``.
#   * **Terminators are ``(?![A-Za-z0-9])``, never ``\b``.** ``_`` is a word
#     character, so ``\b`` both (a) fails to match a real token sitting against
#     an underscore and (b) lets a greedy body BACKTRACK to an internal ``-``
#     and replace only the token's prefix, leaving the secret body in cleartext
#     while the count says it was redacted — a false assurance. The lookbehind
#     forms are ``(?<![A-Za-z0-9])``: they exclude a token that merely
#     continues an alphanumeric run, but deliberately NOT ``_`` or ``-``, which
#     are body characters — a real token glued after one must still match.
#     Narrowing a lookbehind to buy scan speed is a RECALL bug, not a fix; see
#     **Linear** below for the measured instance.
#     ⛔ WIDER BODY CLASS FIRST, NARROWER SECOND (#5470). ``(?![A-Za-z0-9])``
#     permits a narrow body class to stop at a character the WIDER sibling for
#     the same prefix would consume: ``deepseek_api_key`` matches ``[a-z0-9]``
#     while the generic ``sk-`` rule matches ``[A-Za-z0-9_-]``, so the narrow
#     rule could stop at a ``-``/``_``, replace a 32-char PREFIX of a longer
#     token, and (the ``sk-`` anchor now gone) leave the tail in the graph with
#     a redaction counted. The fix is ORDER: the generic rule runs first and
#     consumes every ≥40-char token whole, so the narrow rule only sees what the
#     wider one cannot match. Do NOT instead narrow the terminator to
#     ``(?![A-Za-z0-9_-])`` — that drops a real 32-char key glued to a suffix.
#   * **Visible marker, never a silent cut.** A matched span is replaced by
#     ``[REDACTED:<kind>]``, so a reader of a stored turn can tell a secret was
#     there and that the text is incomplete. Silent loss of fidelity on this
#     same path is the defect class of #4897 (the 5,000-char cut); redaction is
#     meant to remove a fact, not to hide that it was removed. The marker shape
#     follows the structured-redaction convention (``[REDACTED:github_token]``)
#     and document-redaction practice (a bracketed marker in place of a
#     deletion).
#   * **Ordered.** ``sk-ant-…`` is tried before the generic ``sk-…``, or every
#     Anthropic key would be labelled an OpenAI one. Among rules sharing a
#     literal prefix, the rule with the WIDER body class runs first (#5470): a
#     narrower one can stop at a character the wider one consumes, and then
#     neither the prefix-anchored wider rule (its anchor is already replaced)
#     nor the narrower rule (it has already matched) can consume the tail.
#   * **Linear.** No rule may do work proportional to the TEXT once per
#     candidate start; every rule must bound its per-candidate work by a
#     CONSTANT, so the total is O(text) however many candidates the text holds.
#     Three concrete ways to violate it, all measured in this table:
#
#       1. **Restarting from every header.** The private-key rule is a single
#          lazy body with an END-or-end-of-text alternation, so every match
#          consumes to its own END (or to the end of the text) and the scan
#          resumes AFTER it. A rule that instead failed from every header would
#          be O(headers × text) — 40-96 ms on one 5,000-char adversarial turn
#          (#5296), which a whole-session transcript multiplies into minutes.
#       2. **An unbounded class in front of a REQUIRED suffix.**
#          ``-----BEGIN [A-Za-z0-9 ._-]*PRIVATE KEY-----`` is quadratic when the
#          suffix is absent: the label class consumes the tail and then
#          backtracks for the suffix at every start (measured 0.018 s @11k →
#          5.752 s @88k). Bounded at 40 characters it is linear (0.0024 s for
#          the same input).
#       3. **An unbounded first segment behind a REQUIRED delimiter.** The
#          ``jwt`` rule's FIRST segment is bounded at 512 characters for this
#          reason: a dotless ``_eyJ…`` run otherwise had every candidate
#          consume the whole remaining run (0.85 s @55k → 2.83 s @110k →
#          10.50 s @220k).
#
#     ⛔ A NEGATIVE LOOKBEHIND IS NOT A LINEARITY GUARD — cycle 1 of #4911
#     shipped one believing it was, and had to be reverted. Excluding a rule's
#     own body characters from its lookbehind does remove the overlapping
#     candidates, but those body characters are exactly what a real GLUED token
#     looks like, so it buys linearity by DROPPING RECALL: ``(?<![A-Za-z0-9_-])``
#     stopped matching a JWT pasted after ``-``/``_`` (measured ``pre='_' ->
#     {}`` where the pre-change rule returned ``{'jwt': 1}``). Bound the
#     per-candidate WORK; never narrow the lookbehind to buy speed.
#
# Deliberately NOT included: a gitleaks ``generic-api-key``-style rule (context
# match on ``api``/``token``/``secret``/``key`` plus an entropy gate). It would
# redact ordinary transcript prose and configuration lines, and its entropy
# heuristic is neither reproducible nor auditable from this repo. The table is
# extensible by one anchored line when a new credential shape is adopted.
# Shapes a reader may reach for and NOT find here, with the reason: ``ssh-rsa
# AAAA…`` (a public key is not a secret), a bare 64-hex or 40-char base64 body
# with no vendor prefix (matches prose), vendor prefixes with no fixed grammar
# to anchor on
# (``dckr_pat_``, ``pypi-``), a connection URL on a scheme OUTSIDE
# ``_CONNECTION_URL_SCHEMES`` (the closed allow-list's inherent property), and a
# URL whose credential is a bare userinfo token with no ``:``
# (``https://<token>@host`` — the token itself is claimed by its own vendor rule
# where one exists, e.g. ``ghp_``). One anchored line each when they are adopted.

#: The visible replacement. One ``kind`` label per pattern so a reader (and the
#: per-session counter) can tell WHAT was removed without seeing the value.
_REDACTION_VALUE = "[REDACTED:{kind}]"


# ── Connection URLs carrying a password (#5326) ────────────────────────────
#
# ``postgres://user:pw@host`` — the shape a pasted ``.env`` line holds, and the
# one #4911 could not cover: a connection URL has NO vendor prefix to anchor on
# (the scheme is arbitrary and user-defined), so three revisions were built,
# measured against production, and removed. This is the replacement design, and
# each removed revision is answered at the line that answers it:
#
#   1. ``\w+://user:pass@`` matched 176 of 21,277 production turn nodes with 0
#      credentials among them (167 the repo's own documented dev URI, 9 a
#      URL-shape fixture table). Its class was really "any URL with an ``@``":
#      it did not require a password (so ``https://user@host`` and
#      ``https://user:pass@`` qualified) and it did not anchor the scheme.
#      ⇒ the anchor here is a CLOSED scheme allow-list plus a REQUIRED
#      ``user:password`` userinfo, and the host must be host-SHAPED.
#   2. + a dotted-host requirement dropped real credentials on single-label
#      hosts (``@dbserver``, ``@cache``) and IP literals. ⇒ there is deliberately
#      no dotted-host gate: ``_CONNECTION_URL_HOST`` accepts a registered name,
#      a single label, an IPv4/IPv6 literal, and a port.
#   3. + bounded classes "miss a password containing ``/`` or exceeding the
#      bound, while a greedy class swallows up to 200 chars of surrounding text
#      (it destroyed the JSON keys and email values around a URL)".
#      ⇒ the ``/`` claim is a URL-grammar error, not a bound: a raw ``/`` in a
#      URL authority ENDS the authority (it starts the path), so it can never be
#      part of a password and the class must exclude it either way. The
#      swallowing is real and is fixed by CONSTRUCTION — but by TWO
#      constructions, not one: the password class is LAZY, excludes the
#      structured-text delimiters (``_CONNECTION_URL_PASSWORD_STOPS``), and the
#      host is host-shaped and must not be followed by a REACHABLE ``@`` (the
#      two boundary assertions below). Laziness
#      alone is NOT enough: with no host in its OWN authority the walk leaves
#      the URL, crosses the delimiters to the NEXT field's ``@``-token and
#      treats that token's domain as the host — the
#      ``{"url":"postgres://user:pw","email":"ops@example.com"}`` case
#      measured in review of #5326, which destroyed the JSON keys and the
#      address. With both, ``{"url":"postgres://user:pw@host","email":"a@b.com"}``
#      redacts ``pw`` and leaves every key and address byte-identical. A GREEDY
#      class here re-breaks it — the last-``@`` heuristic walks into the next
#      field — measured in review of #5326 and pinned by
#      ``test_a_greedy_class_does_not_swallow_the_surrounding_text``; the
#      host-absent direction is pinned by
#      ``test_a_hostless_url_does_not_swallow_a_following_at_token``.
#      The bound itself (512) is the module's own idiom (see ``jwt``'s 512 and
#      the PEM label's 40): it keeps per-candidate work a LOCAL, auditable
#      constant instead of an argument about which runs can overlap. Its recall
#      residual — a password longer than 512 characters — is recorded below.
#
# Why this is not the entropy/context guess the module refuses: the anchor is a
# literal NAME word for word, exactly like ``aws_secret_access_key`` and the
# ``bearer_token`` pair — the name happens to be the URL's scheme. Nothing here
# scores a value; every rejection is structural (a scheme not on the list, no
# ``:``-separated password, a host that is not host-shaped, or a placeholder).
#
# The list is CLOSED and extensible by one line. It carries the schemes whose
# URL form conventionally puts a PASSWORD in the userinfo — database engines,
# graph/search/cache engines, message brokers, ``docker`` (Tortoise's OWN
# ``TORTOISE_DB_URI`` transport, which really is ``docker://:password@host``),
# the ``http(s)``/``ws(s)`` family (basic auth and provider DSNs such as
# ``SENTRY_DSN``), and the transfer/directory/mail protocols that carry one.
# A CUSTOM scheme is therefore not covered — that is the closed allow-list's
# inherent property, and it is recorded rather than implied.
_CONNECTION_URL_SCHEMES: frozenset[str] = frozenset({
    # Database / graph / search / cache engines
    "postgres", "postgresql", "mysql", "mariadb", "mssql", "oracle",
    "clickhouse", "cassandra", "couchbase", "couchbases", "mongo",
    "mongodb", "mongodb+srv", "redis", "rediss", "neo4j", "bolt",
    "elasticsearch", "opensearch", "influxdb",
    # Message brokers
    "amqp", "amqps",
    # Tortoise's own FalkorDB transport (``TORTOISE_DB_URI``)
    "docker",
    # Web / basic auth / provider DSNs
    "http", "https", "ws", "wss",
    # Transfer, directory and mail protocols whose URL carries a password
    "ftp", "ftps", "sftp", "ssh", "smb", "cifs", "ldap", "ldaps",
    "smtp", "smtps", "imap", "imaps", "pop3", "pop3s",
})

#: Longest first so the alternation cannot settle on a prefix (``redis`` before
#: ``rediss``, ``mongo`` before ``mongodb``) and give back the extra segment as
#: an unmatched tail. Built FROM the frozenset, so the two cannot drift —
#: ``test_every_scheme_in_the_allow_list_is_actually_matched`` pins it.
_CONNECTION_URL_SCHEME_ALT = "|".join(
    re.escape(scheme)
    for scheme in sorted(_CONNECTION_URL_SCHEMES, key=len, reverse=True)
)

#: A host: a registered name (``db``, ``localhost``, ``db.internal``,
#: ``10.0.0.5``, ``my_host``) or a bracketed IPv6 literal. Deliberately NOT a
#: dotted-name gate — see revision 2 above. Bounded at the DNS name limit (255)
#: and at 45 characters for the literal (the longest IPv6 form).
#: ⛔ The trailing character is NOT required to be alphanumeric (an earlier
#: revision required it and that is what created the leak the boundary below
#: exists to prevent): ``host-`` and ``host.`` are matched whole, so the
#: boundary can demand a MAXIMAL host without a trailing ``-``/``.`` being read
#: as "the host ended, and whatever follows is not part of this URL".
_CONNECTION_URL_HOST = (
    r"(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,254}"
    r"|\[[0-9A-Fa-f:.]{2,45}\])"
)

#: Characters that terminate a candidate password even though they are not
#: whitespace or ``/?#``. Two kinds, both of which separate a URL from the
#: structured text around it: (a) characters that CANNOT appear raw in a URL
#: userinfo (``"`` ``<`` ``>`` ``{`` ``}``) and (b) the field delimiters
#: (``'`` ``,`` ``;``) that bound one value from the next in the JSON, CSV and
#: shell pastes this rule meets.
#: ⛔ WITHOUT them the LAZY password walk does not stay in its OWN authority:
#: when the URL has NO host of its own it keeps consuming delimiters until it
#: reaches the NEXT ``@``-token in the run, reads that token's domain as the
#: host and eats every key and value in between — measured in review of #5326
#: on ``{"url":"postgres://user:pw","email":"ops@example.com"}``, where
#: laziness ALONE (the ``@host`` form) was not enough. Each is a RECALL trade
#: (a real password may contain ``'``/``,``/``;``): it is taken deliberately,
#: recorded as residual 5 below, and pinned by
#: ``test_a_hostless_url_does_not_swallow_a_following_at_token`` and
#: ``test_a_password_containing_a_field_delimiter_is_declined_whole``.
_CONNECTION_URL_PASSWORD_STOPS = "\"',;{}<>"

#: Placeholders are not credentials, and refusing them HERE (in the pattern)
#: rather than in a replacement callable is load-bearing: ``re.subn`` counts
#: MATCHES, so a callable that returns the match unchanged would still be
#: counted — which would inflate ``capture_redactions`` on the second pass and
#: break the #4194 double-pass idempotency (the capture path scrubs the same
#: turn twice). Refusing at the pattern level leaves nothing to count.
#:   * ``***`` / ``%2A%2A%2A`` — an already-redacted password (trufflehog's own
#:     refusal; ``sentry-cli`` and the Sentry docs both write ``***``).
#:   * ``[REDACTED:<kind>]`` — OUR marker, so re-scanning is a no-op. Also what
#:     makes the rule order-safe: a specific rule that already claimed a value
#:     used AS a password (``glpat_``, ``sk-``, ``eyJ``) leaves its marker here,
#:     which this rule then declines.
#:   * ``$VAR`` / ``${VAR}`` — an unexpanded reference, not a value (trufflehog
#:     skips ``$``-prefixed passwords for the same reason).
#:   * ``<password>`` — the documentation placeholder form.
_URL_PLACEHOLDER_VALUE = (
    r"(?:\*+|(?:%2[aA])+|\[redacted:[a-z0-9_]+\]"
    r"|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^>]{0,64}>)"
)
_CONNECTION_URL_PLACEHOLDER = rf"(?!{_URL_PLACEHOLDER_VALUE}@)"

#: The prefilter + the structural confirmation, in one anchored shape:
#: ``scheme://user:password@host``.
#:   * ``(?i)`` — a scheme is case-insensitive (``POSTGRES://``); a real paste
#:     may carry either case.
#:   * the userinfo splits on the FIRST ``:`` (RFC 3986: userinfo is
#:     ``user:password``), so the user class excludes ``:`` and ``@``.
#:   * the password is LAZY and terminated by ``@`` — see revision 3 above. It
#:     excludes ``/`` (which ENDS the authority), ``?``/``#`` (which start the
#:     query/fragment), whitespace, and the delimiter stops
#:     (``_CONNECTION_URL_PASSWORD_STOPS`` — see revision 3); it deliberately
#:     ALLOWS ``:`` and ``@``,
#:     because a raw ``:`` in a password is legal and an ``@`` is resolved by the
#:     host-shape requirement (``user:p@ss@host`` redacts ``p@ss`` whole rather
#:     than stopping at the first ``@`` and leaving ``ss`` in the graph).
#:   * ``(?![A-Za-z0-9_@.-])`` — the host must be MAXIMAL: the next character
#:     may be neither a host-body character nor an ``@``. This is what makes the
#:     lazy password pick the LAST ``@`` of the authority rather than the first,
#:     which is the only place a fragment of a real password can be left behind:
#:     on ``postgres://user:pw@abcd-@x`` a lax boundary lets the host class
#:     backtrack to ``abcd`` (its next character is ``-``, not ``@``), the match
#:     settles on the FIRST ``@``, and ``@abcd-`` survives in the graph while the
#:     count reports a redaction — #5470's false-assurance class. With the
#:     maximality requirement the password expands to ``pw@abcd-`` and the whole
#:     span goes. ⛔ The ``-``/``.`` in the excluded set is what stops the
#:     requirement from becoming a leak in the other direction: they are host
#:     characters the class consumes, so excluding them here is redundant, while
#:     a boundary that also excluded them would reject a real ``@host-``/``@host.``
#:     URL whose next character is a sentence's punctuation.
#:   * ``(?![^\s/?#"',;{}<>]{0,512}@)`` — and the host must be the URL's OWN
#:     authority: no further ``@`` may be reachable from the END of the host
#:     through PASSWORD-LEGAL characters. The maximality check alone is NOT
#:     enough: on ``postgres://user:p@ss:123@host`` the host class accepts ``ss``
#:     and the character after it (``:``) is neither a host-body character nor a
#:     password stop, so the first boundary is satisfied, the match settles on
#:     the FIRST ``@``, and ``ss:123`` — the tail of the real password
#:     ``p@ss:123`` — is left in the graph with a redaction reported (#5470
#:     again). With this assertion the password expands across the reachable
#:     ``@`` to ``p@ss:123`` and the whole span goes. The scan is BOUNDED at 512
#:     — the password's own bound — which keeps it a constant-cost lookahead
#:     rather than a re-scan of the run from every candidate start (#5296): a
#:     later ``@`` reachable by a ``<=512`` password is always within 509
#:     characters of the host end, so the bound loses no reachable ``@``. A
#:     ``@`` shielded by a password STOP (`"` `'` `,` `;` `{` `}` `<` `>`)
#:     is NOT reachable — it lies outside the password by the class's own
#:     definition — so it does not force an expansion; that is the delimiter
#:     trade residual 5 records below. Both directions are pinned in
#:     ``tests/test_connection_url_redaction_5326.py``.
#: Only the PASSWORD is replaced (the ``sub`` leaves the port, path, query and
#: fragment outside the match), so the stored record keeps its scheme, user,
#: host and database name and stays diagnostic.
_CONNECTION_URL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?P<scheme>" + _CONNECTION_URL_SCHEME_ALT + r")://"
    r"(?P<user>[^\s/?#:@]{0,64}):"
    + _CONNECTION_URL_PLACEHOLDER +
    r"(?P<password>[^\s/?#"
    + re.escape(_CONNECTION_URL_PASSWORD_STOPS)
    + r"]{1,512}?)@"
    r"(?P<host>" + _CONNECTION_URL_HOST + r")"
    r"(?![A-Za-z0-9_@.-])(?![^\s/?#\"',;{}<>]{0,512}@)"
)

_CONNECTION_URL_REPLACEMENT = (
    r"\g<scheme>://\g<user>:" + _REDACTION_VALUE.format(kind="connection_url")
    + r"@\g<host>"
)

# Recorded residuals, so they are not mistaken for coverage (#5326):
#
#   1. A password LONGER than 512 characters is not matched at all (the bound
#      makes the whole candidate fail, it does not truncate the password). No
#      real credential body reaches it — bcrypt 60, base64url 43, a 256-bit hex
#      key 64, a 512-bit one 128 — and a JWT used AS a password is claimed by the
#      ``jwt`` rule first (whose marker the placeholder gate then declines).
#      Pinned by ``test_the_bounded_password_class_keeps_a_leak_impossible``.
#   2. A CUSTOM scheme is not covered: the allow-list is closed by design (the
#      property the removed revisions lacked — see the note above), so
#      ``import://user:pw@host`` is not matched. One line to add one.
#   3. A raw ``?``/``#`` inside a password is read as the query/fragment start
#      it IS in URL grammar, so ``docker://:P@ssw0rd?x@host`` is not matched —
#      the same reading ``tools/ask_shape_rate.py`` records against the graph
#      client. The percent-encoded form (``%3F``) is matched.
#   4. A URL whose credential is a BARE userinfo token with no ``:``
#      (``https://<token>@host`` — a PAT in a clone URL) is not matched here;
#      the token itself is claimed by its own vendor rule where one exists.
#   5. A raw ``'``/``,``/``;`` (and ``"``/``<``/``>``/``{``/``}``) INSIDE a
#      password is refused: those delimiters are ALSO what separates a password
#      from the NEXT field in a pasted JSON/CSV line, so they terminate the
#      candidate (the recall side of the trade that stops the host-absent
#      swallow in revision 3). A password that really contains one is declined
#      AS A WHOLE — never partially rewritten with a prefix redacted, the
#      #5470 false-assurance direction. The percent-encoded form (``%2C`` /
#      ``%3B`` / ``%27``) IS matched. Pinned by
#      ``test_a_hostless_url_does_not_swallow_a_following_at_token`` and
#      ``test_a_password_containing_a_field_delimiter_is_declined_whole``.
#      ⚠️ A delimiter AFTER the authority's ``@`` is a DIFFERENT thing: it
#      bounds the rule's URL rather than sitting inside the password (a password
#      cannot contain a stop — that is the class's own definition). On
#      ``postgres://user:abc@def,ghi@host`` the matched URL is therefore
#      ``postgres://user:abc@def`` (password ``abc``, host ``def``) and the
#      trailing ``,ghi@host`` is a SEPARATE token OUTSIDE the match, so no byte
#      of the matched span's password survives. The stricter RFC 3986 reading
#      (``,`` is a legal reg-name character, so ``abc@def,ghi`` is one userinfo)
#      is the recall gap this trade accepts, recorded here rather than implied;
#      it is pinned by ``test_a_delimiter_after_the_at_bounds_the_url``.

# ── #5470 — the ``sk-`` family's TAIL CONTINUATION ────────────────────────
#
# Every vendor-anchored ``sk-`` rule stops at the first character outside ITS
# body alphabet, but ``(?![A-Za-z0-9])`` ACCEPTS a following separator. For a
# token whose body continues past that class — ``sk-<32 lowercase>.<8 more>`` —
# the rule therefore replaced only the PREFIX and LEFT THE TAIL in the stored
# turn while ``capture_redactions`` reported the secret as handled: exactly the
# false-assurance class the module header warns about. The ``-``/``_`` tails
# were closed by a dedicated filler rule in PR #5775; daniel-ospina's
# 2026-10-02 measurement on that reviewed head (`sk-<32>` + ONE of 18 non-body
# separators + ``ABCDEFGH``) showed the WHOLE tail still survives for every
# other separator, and kept #5470 open as the record of it. This group is that
# closure, applied to the whole family.
#
# The separator is a RUN of characters that is neither whitespace nor a body
# character (``[^\sA-Za-z0-9]+``). A SPACE is deliberately NOT a separator: it
# is the canonical token terminator, no credential body contains one, so the
# run after it is a separate token rather than a continuation. The run (rather
# than a single character) is what closes ``sk-<32>!^ABCDEFGH`` — two flat
# classes, so per-candidate work stays CONSTANT and the LINEAR rule holds.
#
# The tail's class IS the terminator — it does not defer to ``(?![A-Za-z0-9])``
# alone. It is the union of every BOUNDED body alphabet in this table:
# ``[A-Za-z0-9_-]`` (the ``sk-``/OAuth/GitHub/HF bodies), ``.`` (``jwt``,
# ``slack`` ``xoxe``), ``/``/``+``/``=`` (``aws_secret_access_key``,
# ``bearer_token``). So the span is MAXIMAL over every character this table
# treats as credential material anywhere, and stops only at a character no rule
# in it treats as credential material. That is what makes this a closure of
# #5470's class rather than one more special case: no sibling rule could have
# consumed more of the run. A drift test re-derives that union from the table
# (``test_the_sk_tail_class_covers_the_tables_bounded_body_alphabet``), so a
# future rule with a wider body class is a red test, not a silent re-opening.
#
# ⛔ ONE separator RUN and ONE tail run, and NO nested quantifier (nothing
# repeats a group that itself repeats). The module's LINEAR rule bounds
# per-candidate work by a constant, so a credential-shaped run that is
# INTERRUPTED by a non-body character (``sk-<32>!a^b``) is not consumed by a
# second pass: by this table's own body definition the text after that
# character is a separate token. Recorded and pinned (never silently relied on)
# in ``tests/test_secret_rule_precision_5470.py``.
#
# ⛔ The precision cost is real and deliberate: the continuation can take a
# punctuation-plus-run suffix of a real key (``sk-<32>.strip()`` loses
# ``.strip``). Accepted because the anchor is a 32+-character credential-shaped
# run (prose cannot reach it), and because a partial redaction that still
# reports success is the failure this control exists to prevent — the marker
# makes the span visibly incomplete rather than silently cut.
_SK_TAIL = r"(?:[^\sA-Za-z0-9]+[A-Za-z0-9_./+=-]*)?"

# #17334: match only the field and its separator. An explicit separator wins
# even after "is", so "password is: ..." has the same grammar as "password: ...".
_PASSWORD_PREFIX = rf"""(?ix)
    (?:(?P<query>[?&])(?:[\w.-]{{1,64}}+=)*|(?<![^\s,;:"'`“‘({{\[$>@*|_~=])|(?<=\\u201[8c])|(?P<line>\\(?-i:[nrt])))
    # Don't claim part of a URL username before the connection URL rule.
    (?! (?<=\S\S) [^\s/?#:@]{{1,64}} : {_URL_PLACEHOLDER_VALUE}@ )
    (?<!\[REDACTED:)
    (?:
        (?:[\w.-]{{0,64}}[_.-]|[\w.-]{{0,64}}\[|)(?:password|passwd|(?P<pwd>pwd))
      |(?-i:[A-Z]{{2,64}})(?i:password|passwd|pwd)
      |[A-Za-z][A-Za-z0-9]{{0,64}}(?-i:P)(?i:assword|asswd|wd)
      |(?P<compound>[a-z][a-z0-9]{{1,64}})(?i:password|passwd|pwd)
      |\\+u201[8c](?:password|passwd|pwd)
    )
    (?:\[[\w.-]{{0,32}}\])?\]?[*_~|]*+
    (?(query) (?:[^\S\r\n]|\\+t)*+ = (?:[^\S\r\n]|\\+t)*+ |
        (?> (?:(?P<key_quote>\\*["'”’`]|\\+u201[9d])(?:[ \t]*\])?)?
            (?> (?: (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))++ is (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))*+ )?
                (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))*+ (?P<sep> := | :: | => | : | =(?!=) )[*_~|]*+ (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))*+
                (?:(?: := | :: | => | : | =(?!=) | [-–] )[*_~|]*+ (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))++)?
              | (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))++ (?P<spoken>is|was) (?:[^\S\r\n]|\\+t|\\+u(?:00a0|2009|202f|3000|200[2-9a]))++ ) ) )
"""
_PASSWORD_FIELD = re.compile(_PASSWORD_PREFIX)
_UNICODE_QUOTES = {r"\u201c": r"\u201d", r"\u2018": r"\u2019"}
_QUOTE_PAIRS = {**_UNICODE_QUOTES, '"': '"', "'": "'", "`": "`", "“": "”", "‘": "’", r'\"': r'\"'}
# Escapes and runs of backticks are indivisible. A literal backtick inside
# a code span cannot close a longer delimiter.
_ESCAPE_OR_TICKS = r"\\u201[89cd]|\\[^\r\n]|`++"
_QUOTE_EVENTS = re.compile(_ESCAPE_OR_TICKS + r"""|[\r\n"“”‘]|(?!(?<=\w)['’]\w)['’]""")
_ESCAPED_QUOTE_OPENER = re.compile(r"""(?<!\\)(?:\\\\)*\\"|\\+['”’]""")
_UNICODE_QUOTE_OPENER = re.compile(r"(\\+)u201([8c])")
_REDACTED_VALUE = re.compile(r"\[REDACTED:[a-z0-9_]++\]")
_MARKER_TAIL = re.compile(r"\[REDACTED:[a-z0-9_]++\]$")
# A bare value has no escapes: a backslash is ordinary text unless it escapes
# a quote/backtick/backslash, so `\ `, `\&`, `\;` must still break the field.
# A JSON `\n` / `\r` / `\t` escape is a line boundary, like a raw newline.
_BARE_ESCAPE = r"""\\u201[89cd]|\\["'`]|\\\\|`++"""
_JSON_LINE_ESCAPE = r"\\[nrt]"
_JSON_BREAKS = (r"\r", r"\n", r"\t")


_QUOTE_CHARS = re.compile(r'["\'”’]')


def _quote_event_run(text: str, event: re.Match[str]) -> int:
    token = event[0]
    if not token.startswith("\\"):
        return 0  # pairs consumed by the lexer: an unescaped delimiter
    quote_index = event.end() - 1
    run_start = quote_index
    while run_start > 0 and text[run_start - 1] == "\\":
        run_start -= 1
    return quote_index - run_start


def _advance_quotes(text: str, start: int, stop: int, stack: list[str],
                    runs: list[int] | None = None) -> None:
    """Track enclosing quotes between fields, including JSON inside backticks."""
    for event in _QUOTE_EVENTS.finditer(text, start, stop):
        token = event[0]
        if token in ("\r", "\n"):
            stack.clear()
            if runs is not None:
                runs.clear()
            continue
        if not (token in _QUOTE_PAIRS or token.startswith("`")):
            continue
        run = _quote_event_run(text, event)
        match = None
        for idx in range(len(stack) - 1, -1, -1):
            if stack[idx] == token and (runs is None or runs[idx] == run):
                match = idx
                break
        if (match is None and runs is not None and token.startswith("\\")
                and stack):
            top = runs[-1]
            if run != 2 * top + 1:
                for idx in range(len(stack) - 1, -1, -1):
                    if (stack[idx] == token and run >= runs[idx]
                            and (run - runs[idx]) % 2 == 0):
                        match = idx
                        break
        if match is not None:
            del stack[match:]
            if runs is not None:
                del runs[match:]
            continue
        if token.startswith("`"):
            if not any(item.startswith("`") and (runs is None or runs[idx] == run)
                       for idx, item in enumerate(stack)):
                stack.append(token)
                if runs is not None:
                    runs.append(run)
        elif token in _QUOTE_PAIRS:
            pos = event.start()
            if token == r'\"' and '"' not in stack:
                continue  # escaped delimiters enclose text inside JSON strings
            if pos and text[pos - 1].isalnum():
                continue  # e.g. James' password or a 20" display
            closer = _QUOTE_PAIRS[token]
            if not any(item == closer and (runs is None or runs[idx] == run)
                       for idx, item in enumerate(stack)):
                stack.append(closer)
                if runs is not None:
                    runs.append(run)


def _line_break_matches(run_len: int, expected: int | frozenset[int]) -> bool:
    return run_len == expected if isinstance(expected, int) else run_len in expected


def _quoted_value_end(
    text: str, start: int, closing: str, outer_closings: frozenset[str],
    line_break_run: int | frozenset[int] = 1,
) -> int:
    """A clipped passphrase cannot cross a line or its enclosing string.

    A JSON escaped line break is a line break: values never extend onto
    another line (#17334), so an unterminated quote leaves the note after
    it byte-identical.
    """
    if closing.lstrip("\\").startswith("u201"):
        index = start
        length = len(text)
        base_run = (line_break_run if isinstance(line_break_run, int)
                    else min(line_break_run))
        enclosing_run = max(0, base_run - 1)
        while index < length:
            if text.startswith(closing, index):
                return index
            char = text[index]
            if char in "\r\n":
                return index
            if char == '"':
                run = index
                while run > start and text[run - 1] == "\\":
                    run -= 1
                if index - run == enclosing_run and '"' in outer_closings:
                    return run
                index += 1
                continue
            if char == "\\":
                run_end = index
                while run_end < length and text[run_end] == "\\":
                    run_end += 1
                run_len = run_end - index
                if run_end < length and text[run_end] in "nrt":
                    if _line_break_matches(run_len, line_break_run):
                        return index
                elif (run_end < length and text[run_end] in "\"'”’"
                      and run_len == enclosing_run and enclosing_run > 0):
                    return index
                index = run_end + 1 if run_end < length else run_end
                continue
            index += 1
        return length
    if closing.startswith("\\"):
        return _escaped_quoted_value_end(
            text, start, _backslash_layers(closing), closing[-1])
    in_json = '"' in outer_closings
    cursor = start
    skip_until = start
    for event in _QUOTE_EVENTS.finditer(text, start):
        pos = event.start()
        token = event[0]
        if pos < skip_until and token and set(token) == {"\\"}:
            continue
        if token in ("\r", "\n"):
            return pos
        if token in outer_closings:
            if token.startswith("\\"):
                run_start = event.end() - 1
                while run_start > 0 and text[run_start - 1] == "\\":
                    run_start -= 1
                return run_start
            return pos
        if token.startswith("\\"):
            run_end = pos
            while run_end < len(text) and text[run_end] == "\\":
                run_end += 1
            skip_until = run_end
            if ((in_json or (isinstance(line_break_run, int)
                             and line_break_run > 1)
                     or not isinstance(line_break_run, int))
                    and _line_break_matches(run_end - pos, line_break_run)
                    and run_end < len(text)
                    and text[run_end] in "nrt"):
                return pos
        if in_json and token in _JSON_BREAKS:
            return pos
        if pos < cursor or token != closing:
            continue
        if closing in ("'", '"') and text.startswith(closing, pos + 1):
            cursor = pos + 2  # doubled YAML / CSV delimiter
            continue
        return pos
    return len(text)


def _unescape_char(char: str) -> str:
    return {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}.get(char, char)


def _backslash_layers(token: str) -> int:
    run = len(token) - len(token.lstrip("\\"))
    return run.bit_length()


def _decoded_events(
    text: str, start: int, layers: int,
) -> Iterable[tuple[str, int, int]]:
    """Decode JSON string escape layers, keeping each char's raw span."""
    events: Iterable[tuple[str, int, int]] = (
        (text[i], i, i + 1) for i in range(start, len(text))
    )
    for _ in range(layers):
        def decode(source: Iterable[tuple[str, int, int]]) -> Iterable[tuple[str, int, int]]:
            tokens = iter(source)
            for char, raw_start, raw_end in tokens:
                if char == "\\":
                    nxt = next(tokens, None)
                    if nxt is None:
                        yield ("\\", raw_start, raw_end)
                    else:
                        yield (_unescape_char(nxt[0]), raw_start, nxt[2])
                else:
                    yield (char, raw_start, raw_end)

        events = decode(events)
    return events


def _escaped_quoted_value_end(
    text: str, start: int, layers: int, quote_char: str,
) -> int:
    """End of a quoted value in a JSON-escaped view."""
    escaped = False
    for char, raw_start, raw_end in _decoded_events(text, start, layers):
        if raw_end == raw_start + 1 and text[raw_start] == '"':
            return raw_start
        if char in "\r\n\t":
            return raw_start
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == quote_char:
            return raw_start
    return len(text)


def _fence_key(token: str) -> str | int:
    # Repeated lookups of a long outer run must not compare its bytes for
    # every inner field. A backtick delimiter is identified by length alone.
    return len(token) if token.startswith("`") else token


def _fence_end(
    positions: dict[str | int, deque[int]], start: int, fence: str, stack: list[str],
    *, query: bool = False,
) -> int | None:
    """Find the next equal run before a line break or enclosing delimiter.

    Unmatched fences leave the rest of the line available for other fields.
    Searches move forward, so each indexed position is discarded at most once.
    """
    def next_position(token: str) -> int | None:
        queue = positions.get(_fence_key(token))
        while queue and queue[0] < start:
            queue.popleft()
        return queue[0] if queue else None

    end = next_position(fence)
    if end is None:
        return None
    boundaries = ("\r", "\n", *stack)
    if query:
        boundaries += ("&", "#")
    if '"' in stack:
        boundaries += _JSON_BREAKS
    for token in boundaries:
        stop = next_position(token)
        if query and token != fence and token in ("'", '"', r'\"'):
            queue = positions.get(token)
            while (queue and len(queue) > 1 and queue[0] < end
                   and queue[1] == queue[0] + len(token)):
                queue.popleft()
                queue.popleft()
            stop = queue[0] if queue else None
        if stop is not None and stop < end:
            return None
    return end


# Commas and semicolons separate prose fields but are legal query bytes.
_ESCAPED_PROSE = re.compile(r"\\u(?:201[34]|2026|3002)")
_FIELD_BREAK = re.compile(
    rf"""{_BARE_ESCAPE}|{_JSON_LINE_ESCAPE}|\\u(?:201[34]|2026|3002)|[\s,;<>—–。…]|&[\w.-]++=|["'”’]""")
_QUERY_BREAK = re.compile(
    rf"""{_BARE_ESCAPE}|{_JSON_LINE_ESCAPE}|\\u(?:201[34]|2026|3002)|[\s&#"'”’—–。…]""")
# A query parameter value runs to its own delimiter, past any container inside it.
_QUERY_TAIL_STOP = re.compile(r"\\u(?:201[34]|2026|3002)|[\s&#—–。…]")
# A bracketed value under a JSON password key is replaced as a whole: judging
# whether it is valid JSON would need bounds, and a bounded answer is where a
# partial span came from. One linear bracket pass per escape layer answers
# every lookup.
_BRACKET_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’"}


def _preceded_by_escape(text: str, index: int) -> bool:
    """An odd backslash run right before ``index`` escapes that character."""
    run = 0
    pos = index - 1
    while pos >= 0 and text[pos] == "\\":
        run += 1
        pos -= 1
    return run % 2 == 1


def _pop_bracket(
    stack: list[tuple[int, str, int]], char: str, index: int, newlines: int,
    ends: dict[int, tuple[int, bool]],
) -> None:
    if not stack or char != ("]" if stack[-1][1] == "[" else "}"):
        stack.clear()
        return
    opener, _, opener_line = stack.pop()
    ends[opener] = (index, newlines > opener_line)


def _raw_container_spans(text: str) -> dict[int, tuple[int, bool]]:
    """Every balanced bracket span in one linear pass."""
    ends: dict[int, tuple[int, bool]] = {}
    stack: list[tuple[int, str, int]] = []
    quote = ""
    escaped = False
    newlines = 0
    last_sig = ""
    for index, char in enumerate(text):
        if char in "\r\n":
            escaped = False
            newlines += 1
            continue
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote in ('"', "'"):
                escaped = True
            elif char == quote:
                quote = ""
                last_sig = char
            continue
        if char in " \t":
            continue
        if char in _BRACKET_QUOTES:
            if char in ("'", "‘") and index and text[index - 1].isalnum():
                last_sig = char
                continue
            if char == '"' and _preceded_by_escape(text, index):
                last_sig = char
                continue
            if stack and last_sig in "{[,:":
                quote = _BRACKET_QUOTES[char]
            last_sig = char
            continue
        if char in "[{":
            if not _preceded_by_escape(text, index):
                stack.append((index, char, newlines))
        elif char in "]}":
            _pop_bracket(stack, char, index + 1, newlines, ends)
        last_sig = char
    return ends


def _enclosing_string_limit(text: str, start: int, *,
                            closer: str | None = None,
                            run: int = 0,
                            quote_map: dict[tuple[str, int], list[int]] | None = None,
                            line_breaks: list[int] | None = None) -> int:
    """End of the enclosing string (plain or escaped), or line end."""
    if closer is None:
        index = start
        while index < len(text):
            char = text[index]
            if char in "\r\n":
                return index
            if char == "\\":
                index += 2
                continue
            if char == '"':
                return index
            index += 1
        return len(text)
    if quote_map is not None:
        positions = quote_map.get((closer[-1], run))
        quoted_end = len(text)
        if positions:
            index = bisect_left(positions, start)
            if index < len(positions):
                quoted_end = positions[index]
        if line_breaks is not None:
            index = bisect_left(line_breaks, start)
            if index < len(line_breaks):
                return min(quoted_end, line_breaks[index])
        return quoted_end
    for event in _QUOTE_EVENTS.finditer(text, start):
        token = event[0]
        if token in ("\r", "\n"):
            return event.start()
        if token == closer and _quote_event_run(text, event) == run:
            return event.start()
    return len(text)


def _local_container_end(text: str, start: int, *,
                         quote_run: int = 0,
                         limit: int | None = None) -> tuple[int, bool] | None:
    """Balanced bracket span from `start`, independent of outer quote state."""
    opener = text[start]
    closer = "]" if opener == "[" else "}"
    depth = 0
    index = start
    quote = ""
    escaped = False
    stop = len(text) if limit is None else min(limit, len(text))
    if text.find(closer, start + 1, stop) == -1:
        return None
    while index < stop:
        char = text[index]
        if char in "\r\n":
            return None
        if index - start > 4096:
            return None
        if char == "\\" and index + 1 < len(text):
            run_end = index
            while run_end < len(text) and text[run_end] == "\\":
                run_end += 1
            run_len = run_end - index
            if (quote_run and run_end < len(text)
                    and text[run_end] in "\"'”’"
                    and run_len == quote_run):
                return None  # closes the enclosing escaped string
            if run_end < len(text) and text[run_end] in "nrt":
                return None  # a decoded line break ends the value
            index = run_end + 1 if run_end < len(text) else run_end
            continue
        if quote:
            if escaped:
                escaped = False
            elif char == "\\" and quote in ('"', "'"):
                escaped = True
            elif char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
        elif char == "\\" and index + 1 < len(text):
            index += 2
            continue
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index + 1, False
        index += 1
    return None


def _escaped_container_spans(
    text: str, layers: int,
) -> dict[int, tuple[int, bool]]:
    """Every balanced bracket span in a JSON-escaped view, one linear pass."""
    ends: dict[int, tuple[int, bool]] = {}
    stack: list[tuple[int, str, int]] = []
    quote = ""
    escaped = False
    newlines = 0
    last_sig = ""
    for token, raw_start, raw_end in _decoded_events(text, 0, layers):
        if raw_end == raw_start + 1:
            raw_char = text[raw_start]
            if raw_char == '"':
                quote = ""
                escaped = False
                stack.clear()
                last_sig = ""
                continue  # an outer wrapper string boundary
            if raw_char in "\r\n":
                quote = ""
                escaped = False
                newlines += 1
                continue
        if token in "\r\n":
            newlines += 1
        if quote:
            if escaped:
                escaped = False
            elif token == "\\" and quote in ('"', "'"):
                escaped = True
            elif token == quote:
                quote = ""
                last_sig = token
            continue
        if token in " \t\r\n":
            continue
        if escaped:
            escaped = False
            continue
        if token == "\\":
            escaped = True
            continue
        if token in _BRACKET_QUOTES:
            if token in ("'", "‘") and last_sig.isalnum():
                last_sig = token
                continue
            if stack and last_sig in "{[,:":
                quote = _BRACKET_QUOTES[token]
            last_sig = token
            continue
        if token in "[{":
            stack.append((raw_start, token, newlines))
        elif token in "]}":
            _pop_bracket(stack, token, raw_end, newlines, ends)
        last_sig = token
    return ends


def _decode_span(text: str, start: int, end: int, layers: int) -> str:
    parts: list[str] = []
    for token, raw_start, _ in _decoded_events(text, start, layers):
        if raw_start >= end:
            break
        parts.append(token)
    return "".join(parts)


_QUERY_PARAM = re.compile(r"&[\w.-]{0,64}=")
_PROSE_TAIL_BOUNDARIES = "—–。…"


def _enclosing_quote_run(text: str, pos: int, stack: list[str],
                         runs: list[int] | None = None,
                         quote_map: dict[tuple[str, int], list[int]] | None = None,
                         ) -> int:
    """Backslash depth of the quote opening the string containing ``pos``."""
    floor = max(0, pos - 512)
    first = _QUOTE_CHARS.search(text, floor, pos)
    if first is None:
        return runs[-1] if runs else 0
    ordered: list[int] = [first.start()]
    ordered.extend(match.start()
                   for match in _QUOTE_CHARS.finditer(text, first.end(), pos))

    def quote_run_at(index: int) -> int:
        run_start = index
        while run_start > floor and text[run_start - 1] == "\\":
            run_start -= 1
        raw = index - run_start
        return raw if raw % 2 else 0

    by_run: dict[int, list[int]] = {}
    for quote_index in ordered:
        by_run.setdefault(quote_run_at(quote_index), []).append(quote_index)

    def before(positions: list[int], limit: int) -> int:
        index = bisect_left(positions, limit) - 1
        return positions[index] if index >= 0 else -1

    def structural_before(quote_index: int, run: int) -> bool:
        probe = quote_index - run - 1
        while probe >= floor and text[probe] in " \t":
            probe -= 1
        return probe < floor or text[probe] in "{[\n\r,:\t\""

    memo: dict[tuple[int, int, int], bool] = {}

    def valid_opener(quote_index: int, run: int, depth: int = 0) -> bool:
        if run == 0:
            return structural_before(quote_index, run)
        if depth > 6:
            return False
        key = (quote_index, run, depth)
        cached = memo.get(key)
        if cached is not None:
            return cached
        parent_run = (run - 1) // 2
        candidates = by_run.get(parent_run, ())
        scan = before(candidates, quote_index - run)
        found = False
        while scan >= floor:
            if structural_before(scan, parent_run):
                probe = scan + 1
                while probe < len(text) and text[probe] in " \t":
                    probe += 1
                opener_ok = (probe < len(text)
                             and text[probe] in "{[\\")
                if opener_ok and valid_opener(scan, parent_run, depth + 1):
                    found = True
                    break
            scan = before(candidates, scan)
        memo[key] = found
        return found

    def has_closer(quote_index: int, run: int) -> bool:
        target = text[quote_index]
        if quote_map is not None:
            positions = quote_map.get((target, run), ())
            return bisect_left(positions, pos) < len(positions)
        for event in _QUOTE_EVENTS.finditer(text, pos):
            token = event[0]
            if token in ("\r", "\n"):
                return False
            if ((token == target or token[-1] == target)
                    and _quote_event_run(text, event) == run):
                return True
        return False

    index = before(ordered, pos)
    while index >= floor:
        run = quote_run_at(index)
        if (structural_before(index, run) and valid_opener(index, run)
                and (run == 0 or has_closer(index, run))):
            return run
        index = before(ordered, index)
    if runs:
        return runs[-1]
    return 0


_TABLE_LINE_START = re.compile(r"""(?:^|\n|\\n|[\"'])[ \t]*\|""")
def _has_separator_row(line: str) -> bool:
    """Linear check for a markdown table rule inside ``line``."""
    index = 0
    length = len(line)
    while index < length:
        start = index
        while index < length and line[index] not in "\n\"'":
            if line[index] == "\\" and line.startswith("\\n", index):
                break
            index += 1
        segment = line[start:index].strip(" \t")
        if (segment and "|" in segment and "-" in segment
                and not (set(segment) - set("|-: \t"))):
            return True
        if index >= length:
            break
        index += 2 if line.startswith("\\n", index) else 1
    return False


def _marker_json_continues(text: str, end: int, *, braces: bool) -> bool:
    """True when a JSON value still follows a marker: a closer or a next field.

    Prose after a marker (`[REDACTED:password] end`, `... BP 120/80, "Mark"`)
    or a bracketed note (`[REDACTED:password] is in [brackets]`) is not part
    of the value. Only inside an object can a comma or an unclosed bracket
    continue it.
    """
    token_start = end
    while token_start < len(text) and text[token_start] in " \t.-_:!@#$%*+=/~^&":
        token_start += 1
    token_end = token_start
    while (token_end < len(text) and not text[token_end].isspace()
           and text[token_end] not in ",;\"'}]"):
        token_end += 1
    if (token_start >= len(text)
            or not _PASSWORD_SIGNAL.search(text, token_start, token_end)):
        return False
    probe = end
    has_alnum = False
    while probe < len(text) and text[probe] not in "\r\n\"'":
        char = text[probe]
        if char.isalnum():
            has_alnum = True
        if char in "[{":
            closing = "]" if char == "[" else "}"
            depth = 1
            scan = probe + 1
            while scan < len(text) and text[scan] not in "\r\n\"'":
                if text[scan] == char:
                    depth += 1
                elif text[scan] == closing:
                    depth -= 1
                    if depth == 0:
                        break
                scan += 1
            if depth:
                return braces  # an unclosed container inside an object
            probe = scan + 1
            continue
        if char in "}]":
            return braces and has_alnum
        if char == "," and braces:
            after = probe + 1
            while after < len(text) and text[after] in " \t":
                after += 1
            if after >= len(text) or text[after] in "\"'\\{[(}]":
                return True  # a next field follows the comma
        probe += 1
    return False


def _container_tail_end(text: str, start: int, *, escaped: bool = False,
                        json_container: bool = False,
                        amp_boundary: bool = True,
                        table: bool = False,
                        braces_boundary: bool = True,
                        stack: list[str] | None = None,
                        quote_run: int = 0,
                        line_break_run: int | frozenset[int] | None = None) -> int:
    """End of an attached container tail token, or start when none."""
    stop = len(text)
    index = start
    has_alnum = False
    while index < stop:
        char = text[index]
        if char.isspace() or char in _PROSE_TAIL_BOUNDARIES:
            break
        if char in "\"'”’`":
            break
        if char == "|" and table:
            break  # a table cell delimiter, not a continuation
        if char in "])}":
            if char == "}" and braces_boundary:
                break
            probe = index
            while probe < stop and text[probe] in "])}":
                probe += 1
            following = text[probe:probe + 1]
            if following == ":":
                if not text[probe + 1:probe + 2].isalnum():
                    break  # `]: note` closes; `):hunter2` keeps the token
            elif (probe - index > 1
                    or not following or following.isspace()
                    or following in ",;)]}([{\"'`”’"
                    or following in _PROSE_TAIL_BOUNDARIES
                    or _QUERY_PARAM.match(text, probe)):
                break
            index = probe
            continue
        elif char == ",":
            following = text[index + 1:index + 2]
            if (index == start or not has_alnum or not following
                    or following.isspace() or following in "\"'}]"):
                break  # a separator: glued tails (`abc,def`) continue
        elif char in ";<>":
            if not (json_container and char == ";"):
                break
        elif char == "&" and (
                escaped or (amp_boundary and _QUERY_PARAM.match(text, index))):
            break
        if char in "[{":
            nested = _local_container_end(text, index, quote_run=quote_run)
            if nested is None:
                break
            has_alnum = True
            index = nested[0]
            continue
        if char == "\\" and index + 1 < stop:
            run_end = index
            while run_end < stop and text[run_end] == "\\":
                run_end += 1
            run_len = run_end - index
            if run_end < stop and text[run_end] in "\"'”’":
                if run_len == quote_run or quote_run == 0:
                    break  # closes a string, or wraps prose in an open one
                index = run_end + 1
                continue
            if (run_end < stop and text[run_end] == "u"
                    and run_end + 5 <= stop):
                token_end = run_end + 5
                if stack and text[index:token_end] in stack:
                    break
                try:
                    decoded = chr(int(text[run_end + 1:token_end], 16))
                except ValueError:
                    decoded = ""
                if decoded:
                    if decoded in _PROSE_TAIL_BOUNDARIES:
                        break
                    if decoded.isalnum():
                        has_alnum = True
                index = token_end
                continue
            nxt = text[run_end] if run_end < stop else ""
            if nxt in "nrt":
                break
            index = run_end
            continue
        if char.isalnum():
            has_alnum = True
        index += 1
    return index if has_alnum else start


def _marker_span_has_text(text: str, index: int, end: int) -> bool:
    """True when a quoted value carries a token after its marker."""
    while index < end:
        char = text[index]
        if char == "\\" and index + 1 < end:
            nxt = text[index + 1]
            if nxt == "u" and index + 6 <= end:
                try:
                    decoded = chr(int(text[index + 2:index + 6], 16))
                except ValueError:
                    decoded = ""
                if decoded.isalnum():
                    return True
                index += 6
                continue
            if _unescape_char(nxt).isalnum():
                return True
            index += 2
            continue
        if char.isalnum():
            return True
        index += 1
    return False


def _escaped_bare_value_end(text: str, start: int, layers: int) -> int:
    """End of an unquoted value in an escaped-JSON field."""
    line_runs = {1 << k for k in range(0, max(1, layers) + 1)}
    pending_line_start: int | None = None
    pending_line_end = -1
    for token, raw_start, raw_end in _decoded_events(text, start, layers):
        if pending_line_start is not None:
            if token in "nrt" and raw_start == pending_line_end:
                return pending_line_start
            pending_line_start = None
        if token == "\\" and raw_end - raw_start in line_runs:
            pending_line_start = raw_start
            pending_line_end = raw_end
            continue
        if token == "&" and re.match(r"&[\w.-]{1,64}=", text[raw_start:raw_start + 70]):
            return raw_start
        if token in "&#":
            following = text[raw_end:raw_end + 1]
            if following and (following.isalnum() or following in "_-"):
                continue
            return raw_start
        if token.isspace() or token in ",;\"'”’}]":
            return raw_start
    return len(text)


def _json_value_end(text: str, start: int, stack: list[str], *,
                    break_ampersand: bool = False) -> int:
    """A bare JSON-field value runs to its structural delimiter."""
    index = start
    length = len(text)
    outer_string = '"' in stack or r'\"' in stack
    while index < length:
        char = text[index]
        if char in "\r\n":
            break
        if char == "\\" and index + 1 < length:
            nxt = text[index + 1]
            if nxt in "nrt" and outer_string:
                break
            index += 2
            continue
        if char == "[":
            marker = _REDACTED_VALUE.match(text, index)
            if marker is not None:
                index = marker.end()
                continue
        if char in ",}]":
            if char == ",":
                after = index + 1
                while after < length and text[after] in " \t":
                    after += 1
                if (after < length
                        and text[after] not in ",}]\"'\\{["
                        and text[index + 1] not in " \t\r\n"
                        and not re.match(r"[\w.-]{1,64}[ \t]*[:=]",
                                         text[after:after + 72])):
                    index += 1
                    continue
            break
        if char == ";":
            break
        if char in " \t":
            look = index + 1
            while look < length and text[look] in " \t":
                look += 1
            if (look < length
                    and (text[look] in "\"';:"
                         or (_PASSWORD_SIGNAL.search(text, start, index)
                             and not _REDACTED_VALUE.match(text, look)))):
                break
            index += 1
            continue
        if char == "&" and (break_ampersand or re.match(r"&[\w.-]{0,64}=", text[index:index + 70])):
            break  # a query continuation, not part of the JSON value
        if char == '"' and '"' in stack:
            break
        index += 1
    while index > start and text[index - 1] in " \t":
        index -= 1
    return index
_PASSWORD_SIGNAL = re.compile(r"[\d_@#$%*+=/~^&]|[.!](?=\w)")
_PASSWORD_UNIT = (
    r"(?:alphanumeric|char(?:acter)?s?|letters?|"
    r"digits?|symbols?|words?|bytes?|bits?|days?|weeks?|months?|years?|hours?|"
    r"minutes?|long|old|min|max)"
)
# A range needs a second endpoint or a comparison with a unit. The "to"
# in "123456 to log in" introduces neither. All runs are possessive.
_POLICY_MEASURE = re.compile(
    r"(?:\d{1,2}\+?(?:\s*(?:[–-]|to|or)\s*\d{1,2}\+?)?\s*"
    r"(?:characters?|letters?|digits?|symbols?|words?|days?|weeks?|months?|"
    r"years?|hours?|minutes?|long|old)\b)",
    re.IGNORECASE)
_FILLER_WORDS = frozenset({
    "set", "to", "now", "it", "that", "is", "be", "are", "was",
    "were", "equal", "equals", "has", "been", "changed",
})
_LEAD_WORDS = frozenset({
    "this", "the", "value", "secret", "token", "phrase", "passphrase",
    "text", "field", "entry",
})
_PROSE_VALUE_WORDS = frozenset({
    "a", "an", "and", "are", "as", "ask", "at", "be", "been", "being",
    "but", "by", "can", "cannot", "change", "characters", "check", "click",
    "could", "did", "do", "does", "enter", "for", "forgot", "from", "had",
    "has", "have", "he", "help", "her", "here", "his", "if", "in", "is",
    "it", "link", "local", "may", "might", "minimum", "must", "my", "new",
    "not", "of", "on", "optional", "or", "our", "please", "policy",
    "remember", "required", "reset", "said", "see", "sent", "she", "should",
    "stored", "that", "the", "their", "then", "there", "these", "they",
    "this", "those", "to", "update", "use", "visit", "was", "we", "were",
    "will", "with", "would", "you", "your", "expires", "expire", "hidden",
    "incorrect", "expired", "never", "soon", "auto-lock", "rotated",
    "managed", "passed", "sensitive", "case", "security", "enabled",
    "disabled", "valid", "invalid", "require", "requires", "up", "changed",
    "correct", "wrong", "ok", "okay", "active", "inactive", "ready",
    "updated", "created", "deleted", "shared", "visible", "safe", "secure",
    "temporary", "permanent", "default", "standard", "weak", "strong",
    "fine", "good", "bad", "email", "note", "call", "message", "contact",
    "tell",
})
_PASSWORD_MEASURE = re.compile(rf"""(?ix)
    \d++ (?: \+ | [–-]\d++ | ) (?: [ \t]++ | - )
    (?: {_PASSWORD_UNIT}
      | (?:to|or) [ \t]++ (?: \d++ | (?:more|fewer|less|above|below|under|over) [ \t]++ {_PASSWORD_UNIT} )
    ) \b
""")
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?+(?:[eE][+-]?[0-9]++)?+")


def _bare_value_end(text: str, start: int, query: bool, stack: list[str],
                    line_break_run: int | frozenset[int] = 1) -> int:
    skip_until = start
    for event in (_QUERY_BREAK if query else _FIELD_BREAK).finditer(text, start):
        token = event[0]
        if (event.start() < skip_until and token
                and set(token) == {"\\"}):
            continue
        if token.startswith("\\"):
            run_end = event.start()
            while run_end < len(text) and text[run_end] == "\\":
                run_end += 1
            skip_until = run_end
            if (text[run_end:run_end + 1] in "nrt"
                    and re.match(r"[ \t]*[\w.-]{1,32}[ \t]*:",
                                 text[run_end + 1:run_end + 40])):
                return event.start()
            if (("'" in stack or '"' in stack
                 or not isinstance(line_break_run, int) or line_break_run > 1)
                    and _line_break_matches(run_end - event.start(), line_break_run)
                    and run_end < len(text)
                    and text[run_end] in "nrt"):
                return event.start()
        if token in _JSON_BREAKS:
            return event.start()
        if _ESCAPED_PROSE.fullmatch(token):
            return event.start()  # an escaped prose delimiter, not value text
        if token.startswith("\\") and token not in stack:
            continue  # escaped quote inside a bare value
        if (token.startswith("\\") and event.start() == start
                and len(token) == 2 and token[1] in "'\"”’`"):
            following = text[event.end():event.end() + 1]
            if (following and not following.isspace()
                    and following not in ":;,)]}\"'"):
                continue  # an escaped opener at the value head is data
        if token.startswith("\\") and event.start() > start and text[event.start() - 1] == "\\":
            if token in stack or token in _QUOTE_PAIRS.values():
                following = text[event.end():event.end() + 1]
                if following and (following.isalnum() or following in "_-"):
                    continue  # an internal quote inside the bare value
                run_start = event.start()
                while run_start > start and text[run_start - 1] == "\\":
                    run_start -= 1
                return run_start
            continue  # part of a deeper escape run
        if token.startswith("`") and query and token not in stack:
            continue  # an unmatched backtick is query data
        if token == '"' and query and '"' not in stack:
            if event.start() == start:
                continue
            following = text[event.end():event.end() + 1]
            if following and (following.isalnum() or following in "_-"):
                continue
            tail_end = event.end()
            while tail_end < len(text):
                char = text[tail_end]
                if (char.isspace() or char in "&#"
                        or char in _PROSE_TAIL_BOUNDARIES):
                    break
                tail_end += 1
            if _PASSWORD_SIGNAL.search(text, event.end(), tail_end):
                continue
            return event.end()
        if token in ("”", "’") and query and token not in stack:
            following = text[event.end():event.end() + 1]
            if (following and (following.isalnum()
                               or following in "_-’”’\"'")):
                continue
            tail_end = event.end()
            while tail_end < len(text):
                char = text[tail_end]
                if (char.isspace() or char in "&#"
                        or char in _PROSE_TAIL_BOUNDARIES):
                    break
                tail_end += 1
            if _PASSWORD_SIGNAL.search(text, event.end(), tail_end):
                continue
            return event.end()
        if token in _QUOTE_PAIRS.values() or token.startswith("`"):
            if token in ("'", "’") and event.end() < len(text) and text[event.end()].isalnum():
                continue  # an internal apostrophe
            # An apostrophe is legal query data. Only a real wrapper can
            # turn it into a terminator (e.g. 'https://...?password=abc').
            if token == "'" and query:
                following = text[event.end():event.end() + 1]
                if token not in stack or (following and not following.isspace()
                                          and following not in ",;:.)]}"):
                    continue
            elif token not in stack:
                if query:
                    return event.end()  # consume a stray delimiter, never reopen it
                continue
        return event.start()
    return len(text)


def _trim_password_punctuation(text: str, start: int, end: int) -> int:
    """Keep trailing delimiters intact, including their escape if present."""
    while end > start and (text[end - 1] in """.])}"'`,"""
                             or text[end - 1] in "*|~"):
        closing = text[end - 1]
        if closing == ")" and end - start >= 2 and text[end - 2] == "(":
            break
        if (closing == "]" and end - start >= 11
                and _MARKER_TAIL.search(text[max(start, end - 128):end])):
            break  # a marker's closing bracket is not punctuation
        end -= 1
        if text[end] in "\"'`":
            quote_end = end
            pos = quote_end
            while pos > start and text[pos - 1] == "\\":
                pos -= 1
            if (pos < quote_end and quote_end + 1 < len(text)
                    and text[quote_end + 1] in ",}]"):
                end = pos  # the whole escape closes an enclosing JSON value
            else:
                end -= (quote_end - pos) % 2
    return end


class _RedactionSpan(NamedTuple):
    start: int
    end: int
    quote: str = ""


_QUERY_EVENT = re.compile(r"""\\++(?:["'”’]|u201[89cd]|[nrt])?|`++|[&#\r\n"'‘’“”]""")
_WORD_CHAR = re.compile(r"\w")


def _query_wrapper(
    text: str, start: int, stack: list[str], positions: dict[str | int, deque[int]],
) -> tuple[int, int, int] | None:
    """Preserve a complete wrapper only within a single query parameter.

    An unmatched quote is ordinary query data. Stop at the next parameter
    even inside pasted JSON, without searching the rest of the message.
    """
    first = _QUERY_EVENT.match(text, start)
    if first is None:
        return None
    opener = first[0]
    closing = opener if opener.startswith("`") else _QUOTE_PAIRS.get(opener)
    if unicode_match := _UNICODE_QUOTE_OPENER.fullmatch(opener):
        closing = unicode_match.group(1) + "u201" + ("d" if unicode_match.group(2) == "c" else "9")
    elif opener.endswith(("u2019", "u201d")):
        # A JSON-encoded backslash plus a curly quote is a symmetric
        # delimiter. A quote alone has a power-of-two escape run.
        slashes = len(opener) - 5
        if slashes & (slashes - 1):
            closing = opener
    if closing is None:
        if not _ESCAPED_QUOTE_OPENER.fullmatch(opener):
            return None
        closing = opener
    if opener in stack and (first.end() == len(text) or text[first.end()].isspace()
                            or text[first.end()] in ":;,.!?)]}"):
        return None
    if not positions:
        # Index once. A question mark is legal query data, so a failed search
        # must not rescan the suffix for each later ?password= on this line.
        for event in _QUERY_EVENT.finditer(text, start):
            token = event[0]
            pos = event.start()
            if token.startswith("\\") and token.endswith(("'", '"')):
                # A delimiter at escape depth d uses 2**d - 1 slashes.
                # Earlier pairs encode literal backslashes in the value.
                width = len(token) & -len(token)
                pos = event.end() - width
                token = token[-width:]
            elif token.endswith(("u2019", "u201d")):
                slashes = len(token) - 5
                width = (slashes & -slashes) + 5
                pos = event.end() - width
                token = token[-width:]
            elif token.endswith(("”", "’")):
                pos = event.end() - 1
                token = token[-1]
            if pos != event.start():
                # A matching opener may use the entire escaped delimiter.
                positions[event[0]].append(event.start())
            if (token in ("'", "’", r"\u2019") and pos and _WORD_CHAR.match(text, pos - 1)
                    and _WORD_CHAR.match(text, event.end())):
                continue  # apostrophe within a word
            positions[_fence_key(token)].append(pos)
    end = _fence_end(positions, first.end(), closing, stack, query=True)
    # Only closers inside the value can be doubled. An empty pair includes
    # the opener, so its single remaining quote still closes the field.
    while (end is not None and closing not in stack and closing.endswith(("'", '"'))
           and text.startswith(closing, end + len(closing))):
        later = _fence_end(positions, end + 2 * len(closing), closing, stack, query=True)
        if later is None:
            break  # adjacent field and wrapper closers at a deeper JSON layer
        end = later
    if end is None:
        return None
    return first.end(), end, end + len(closing)


def _key_after_object_sep(text: str, key_start: int, key_quote: str) -> bool:
    """A quoted key sits right after a JSON member separator."""
    index = key_start - len(key_quote) - 1
    while index >= 0 and text[index] in " \t\r\n":
        index -= 1
    return index >= 0 and text[index] in "{,"


class _BraceDepth:
    """Track unclosed object depth up to an index in one forward pass."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.depth = 0
        self.stack: list[str] = []

    def at(self, stop: int) -> int:
        text = self.text
        while self.pos < stop:
            event = _QUOTE_EVENTS.search(text, self.pos, stop)
            chunk_end = event.start() if event is not None else stop
            if not self.stack:
                chunk = text[self.pos:chunk_end]
                self.depth = max(0, self.depth + chunk.count("{") - chunk.count("}"))
            if event is None:
                self.pos = stop
                break
            token = event.group(0)
            if token in ("\r", "\n"):
                self.stack.clear()
            elif token in self.stack:
                del self.stack[self.stack.index(token):]
            elif token in _QUOTE_PAIRS:
                closer = _QUOTE_PAIRS[token]
                if closer not in self.stack:
                    self.stack.append(closer)
            self.pos = event.end()
        return self.depth


def _key_is_indexed(text: str, start: int) -> bool:
    """A quoted key under a bracket is a subscript, not a JSON field."""
    index = start - 1
    if index < 0 or text[index] not in "\"'”’":
        return False
    quote = text[index]
    paired = {"\"": "\"", "'": "'", "”": "”", "’": "’"}[quote]
    index -= 1
    while index >= 0 and text[index] in " \t\\":
        index -= 1
    if not (index >= 0 and text[index] == "["):
        return False
    probe = start
    while (probe < len(text)
           and (text[probe].isalnum() or text[probe] in "_.-[]")):
        probe += 1
    if probe >= len(text) or text[probe] != paired:
        return False
    probe += 1
    while probe < len(text) and text[probe] in " \t":
        probe += 1
    return probe < len(text) and text[probe] == "]"


_YAML_VALUE_PREFIX = re.compile(r"(?:&[^\s,;]{1,1023}|![^\s,;]{1,1023})[ \t]+")
_YAML_BLOCK = re.compile(
    r"[|>](?:[+-][1-9]?|[1-9][+-]?)?(?=[ \t]*(?:#[^\r\n]*)?"
    r"(?:(?:\r\n|\r|\n)|(?:\\+r)?\\+n|$))")
_YAML_SPACING = re.compile(r"[ \t]*(?:#[^\r\n]*)?")
_YAML_KEYISH = re.compile(r"[ \t]*(?:-[ \t]+)?[\w.-]+[ \t]*:(?:[ \t]|$)")
_YAML_BREAK = re.compile(r"(?:\r\n|\r|\n|(?:\\+r)?\\+n)")
_REAL_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_KNOWN_TYPE_NAMES = frozenset({
    "str", "int", "float", "bool", "bytes", "bytearray", "complex",
    "object", "list", "dict", "tuple", "set", "frozenset", "Any",
    "Optional", "Union", "Sequence", "Mapping", "Iterable", "Callable",
    "SecretStr", "None",
})
_TYPE_ATOM_NAME = re.compile(r"(?:[A-Za-z_][\w-]*\.)*([A-Za-z_][\w-]*)")
_TYPE_UNION = re.compile(r"[ \t]*\|[ \t]*")
_TYPE_EQUALS = re.compile(r"([ \t]*)=([ \t]*)")
_TYPE_ANNOTATION_LIMIT = 1024


def _scan_type_atom(text: str, index: int, limit: int) -> tuple[int, str, str] | None:
    """End and names of one annotation atom, with bounded balanced generics."""
    match = _TYPE_ATOM_NAME.match(text, index, limit)
    if match is None:
        return None
    end = match.end()
    last = match.group(1)
    if end < limit and text[end] == "[":
        depth = 0
        probe = end
        budget = limit - end
        quote = ""
        escaped_quote = False
        while probe < limit and budget > 0:
            char = text[probe]
            if quote:
                if escaped_quote:
                    if char == "\\":
                        run_end = probe
                        while run_end < limit and text[run_end] == "\\":
                            run_end += 1
                        if run_end < limit and text[run_end] == quote:
                            quote = ""
                            escaped_quote = False
                            budget -= run_end + 1 - probe
                            probe = run_end + 1
                            continue
                        if run_end < limit:
                            budget -= run_end - probe
                            probe = run_end
                            continue
                        return None
                    if char == quote:
                        quote = ""
                    probe += 1
                    budget -= 1
                    continue
                if char == "\\":
                    probe += 2
                    budget -= 2
                    continue
                if char == quote:
                    quote = ""
                probe += 1
                budget -= 1
                continue
            if char in "\r\n":
                return None
            if char == "\\":
                run_end = probe
                while run_end < limit and text[run_end] == "\\":
                    run_end += 1
                if run_end < limit and text[run_end] in "\"'":
                    quote = text[run_end]
                    escaped_quote = True
                    budget -= run_end + 1 - probe
                    probe = run_end + 1
                    continue
                if run_end < limit:
                    budget -= run_end - probe
                    probe = run_end
                    continue
                return None
            if char in "\"'":
                quote = char
                escaped_quote = False
            elif char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    probe += 1
                    end = probe
                    break
            probe += 1
            budget -= 1
        if depth != 0 or quote:
            return None
    return end, match.group(0), last


def _type_annotation_end(text: str, start: int) -> int | None:
    """End of a typed assignment prefix (`<type> = `), or None."""
    limit = min(len(text), start + _TYPE_ANNOTATION_LIMIT)
    index = start
    recognized = False
    underscore_name = False
    while True:
        atom = _scan_type_atom(text, index, limit)
        if atom is None:
            prefix = _TYPE_ATOM_NAME.match(text, index, limit)
            if (prefix is not None and prefix.end() < limit
                    and text[prefix.end()] == "["):
                return -1  # annotation-like with an unresolved generic bound
            return None
        end, full, last = atom
        if last in _KNOWN_TYPE_NAMES or last[:1].isupper():
            recognized = True
        if "_" in full or "-" in full:
            underscore_name = True
        index = end
        union = _TYPE_UNION.match(text, index, limit)
        if union is None:
            break
        index = union.end()
    equals = _TYPE_EQUALS.match(text, index, limit)
    if equals is None:
        return None
    ws_before = bool(equals.group(1))
    end = equals.end()
    if recognized:
        return end
    # An unrecognized name is an annotation only when it reads like one: a
    # space before `=`, or a quoted/container RHS, plus a value after.
    if not ws_before and (end >= len(text)
                          or text[end] not in "\"'`“”‘’[{"):
        return None
    if end >= len(text) or text[end] in "\r\n":
        return None
    rhs = text[end:min(len(text), end + 80)]
    if not rhs:
        return None
    if rhs[0] in "\"'`“”‘’[{":
        return end
    token_match = re.match(r"[^\s,;]+", rhs)
    first = token_match.group(0) if token_match else ""
    if not first:
        return None
    has_alpha = any(ch.isalpha() for ch in first)
    if (has_alpha
            and (_PASSWORD_SIGNAL.search(first)
                 or (first.isalpha() and first.islower()
                     and first not in _PROSE_VALUE_WORDS)
                 or (first.isalpha() and not first.islower()
                     and not first.istitle() and not first.isupper()))):
        return end
    if underscore_name and _PASSWORD_SIGNAL.search(first):
        return end
    return None


def _annotation_equals_end(text: str, start: int) -> int | None:
    """Fallback end for a typed-looking left side ending in ` = <value>`."""
    line_ends = [index for index in (text.find("\n", start),
                                     text.find("\r", start)) if index != -1]
    limit = min([len(text), start + 128, *line_ends])
    if _REDACTED_VALUE.match(text, start) is not None:
        return None
    match = re.search(r"[ \t]+=[ \t]+", text[start:limit])
    if match is None:
        return None
    lhs = text[start:start + match.start()]
    if not lhs or re.search(r"[\s=]", lhs):
        return None
    if "[" not in lhs and "]" not in lhs and "{" not in lhs and "}" not in lhs:
        return None
    end = start + match.end()
    if end >= len(text) or text[end] in "\r\n":
        return None
    rhs = text[end:min(len(text), end + 80)]
    first = rhs.split(None, 1)[0] if rhs.split(None, 1) else ""
    if not first:
        return None
    if (first[0] in "\"'`“”‘’[{"
            or _PASSWORD_SIGNAL.search(first)
            or (first.isalpha() and first.islower()
                and first not in _PROSE_VALUE_WORDS)
            or (first.isalpha() and not first.islower()
                and not first.istitle() and not first.isupper())):
        return end
    return None


def _yaml_block_content(line: str) -> bool:
    """An unindented first line carries a value, not prose or a table row."""
    stripped = line.lstrip(" \t")
    if not stripped or stripped.startswith("|"):
        return False
    if " " not in stripped and "\t" not in stripped:
        return True
    return bool(_PASSWORD_SIGNAL.search(line))


def _yaml_block_end(text: str, start: int, *, in_string: bool = False) -> int | None:
    """End of a YAML block scalar's indented body, or None when empty."""
    header = _YAML_BLOCK.match(text, start)
    if header is None:
        return None
    after = header.end()
    spacing = _YAML_SPACING.match(text, after)
    pos = spacing.end() if spacing else after
    delimiter = _YAML_BREAK.match(text, pos)
    if delimiter is None:
        return None
    escaped_mode = "\\" in delimiter.group(0)
    line_start = text.rfind("\n", 0, start) + 1
    if escaped_mode:
        scan = start
        while scan > 0:
            char = text[scan - 1]
            if char in "\r\n":
                break
            if char == '"' and not _preceded_by_escape(text, scan - 1):
                break
            if char in "nr" and scan >= 2:
                pos_bs = scan - 1
                while pos_bs > 0 and text[pos_bs - 1] == "\\":
                    pos_bs -= 1
                if pos_bs < scan - 1:
                    break
            scan -= 1
        line_start = scan
    header_line = text[line_start:start]
    stripped_header = header_line.lstrip(" \t")
    base_indent = len(header_line) - len(stripped_header)
    seq_item = stripped_header.startswith("-")
    if seq_item:
        rest = stripped_header[1:]
        base_indent += 1 + len(rest) - len(rest.lstrip(" \t"))
    index = delimiter.end()
    quote_limit = len(text)
    if escaped_mode and in_string:
        probe = delimiter.end()
        while probe < len(text):
            found = text.find('"', probe)
            if found == -1:
                break
            if not _preceded_by_escape(text, found):
                quote_limit = found
                break
            probe = found + 1
    end: int | None = None
    body_break = _YAML_BREAK if escaped_mode else _REAL_LINE_BREAK
    while index < quote_limit:
        separator = body_break.search(text, index)
        if separator is None or separator.start() >= quote_limit:
            stop, next_index = quote_limit, None
        else:
            stop = separator.start()
            next_index = separator.end()
        line = text[index:stop]
        if line.strip():
            indent = len(line) - len(line.lstrip(" \t"))
            if (indent <= base_indent
                    and not (end is None and indent == base_indent
                             and not _YAML_KEYISH.match(line)
                             and (seq_item or _yaml_block_content(line)))):
                break
            end = stop
        if next_index is None:
            break
        index = next_index
    return end


def _line_escape_run(text: str, match_start: int) -> int:
    run = 0
    pos = match_start
    while pos >= 0 and text[pos] == "\\":
        run += 1
        pos -= 1
    return run


def _is_shell_cwd(text: str, start: int) -> bool:
    index = start
    if index < len(text) and text[index] in "\"'":
        index += 1
    if index >= len(text):
        return False
    if text[index] in "/~":
        return True
    return (text[index].isalpha() and index + 2 < len(text)
            and text[index + 1] == ":" and text[index + 2] in "\\/")


def _filler_inner_has_prose(inner: str) -> bool:
    words = re.findall(r"[A-Za-z][A-Za-z'’-]*", inner)
    if not words:
        return False
    for word in words:
        base = re.split(r"['’]", word, maxsplit=1)[0]
        if (base.istitle() or base.isupper() or base.lower() in _PROSE_VALUE_WORDS
                or word.lower() in _PROSE_VALUE_WORDS):
            return True
    return False


def _filler_quoted_has_prose(inner: str) -> bool:
    words = re.findall(r"[A-Za-z][A-Za-z'’-]*", inner)
    if len(words) <= 1:
        return False
    if any(re.fullmatch(r"[A-Z][a-z]+['’]s?", word) for word in words):
        return True  # a possessive proper name (e.g. "Mark's birthday")
    return all(word.lower() in _PROSE_VALUE_WORDS for word in words)


def _filler_lead_ahead(text: str, end: int) -> int:
    """End of a prose lead-in (`this is`, `the value is`), or 0."""
    lead = re.match(
        r"[ \t]+(?:[a-z][a-z'’-]*[ \t]+){0,2}"
        r"(?:is|was|equals?|been|be)[ \t]+",
        text[end:end + 96])
    return end + lead.end() if lead is not None else 0


def _lead_candidate_is_secret(text: str, start: int, end: int) -> bool:
    """A lead-in candidate is explicit (signal or quoted/container)."""
    if _PASSWORD_SIGNAL.search(text, start, end):
        return True
    if start > 0 and text[start - 1] in "\"'“”‘’`([{":
        return True
    return start < len(text) and text[start] in "[{"


def _lead_has_value(text: str, start: int) -> bool:
    """A non-filler token follows the copula, so the lead word was phrasing."""
    pos = start
    limit = min(len(text), start + 128)
    while pos < limit and text[pos] not in "\r\n":
        char = text[pos]
        if char in " \t,;":
            pos += 1
            continue
        word = re.match(r"[A-Za-z]+", text[pos:pos + 64])
        if word and word.group(0).lower() in _FILLER_WORDS:
            pos += word.end()
            tail = re.match(r"['’]s?", text[pos:pos + 4])
            if tail:
                pos += tail.end()
            continue
        return True
    return False


def _at_enclosing_close(
    text: str, index: int, closings: frozenset[str],
) -> bool:
    """True when an unescaped enclosing closing quote starts at ``index``."""
    return bool(closings) and any(
        text.startswith(closing, index)
        and not _preceded_by_escape(text, index)
        for closing in closings)


def _filler_secret_span(
    text: str, end: int, *, spoken: bool = False,
    stack: list[str] | None = None,
    line_break_run: int | frozenset[int] = 1,
    quote_run: int = 0,
) -> tuple[int, int] | None:
    """A secret-like token after filler words such as 'is set to'."""
    pos = end
    closings = frozenset(stack or ())
    while pos < len(text):
        if text[pos] in "\r\n":
            return None
        if text[pos] in " \t,;":
            pos += 1
            continue
        suffix = re.match(r"['’]s?[ \t]+", text[pos:pos + 16])
        if suffix:
            pos += suffix.end()
            continue
        if _at_enclosing_close(text, pos, closings):
            return None
        char = text[pos]
        escaped_opener = _ESCAPED_QUOTE_OPENER.match(text, pos)
        if escaped_opener is not None:
            opener = escaped_opener.group(0)
            start = pos + len(opener)
            stop = _quoted_value_end(
                text, start, opener, closings,
                line_break_run=line_break_run)
            inner = text[start:stop]
            if inner and not _REDACTED_VALUE.fullmatch(text, start, stop):
                if (_POLICY_MEASURE.match(text, start)
                        or _PASSWORD_MEASURE.match(text, start)):
                    return None
                if (not _PASSWORD_SIGNAL.search(inner)
                        and _filler_quoted_has_prose(inner)):
                    return None
                return start, stop
            return None
        if char in "\"'“‘":
            closer = _QUOTE_PAIRS.get(char, char)
            if char in closings or closer in closings:
                return None
            stop = _quoted_value_end(
                text, pos + 1, closer, closings,
                line_break_run=line_break_run)
            inner = text[pos + 1:stop]
            if inner and not _REDACTED_VALUE.fullmatch(text, pos + 1, stop):
                if (_POLICY_MEASURE.match(text, pos + 1)
                        or _PASSWORD_MEASURE.match(text, pos + 1)):
                    return None
                if (not _PASSWORD_SIGNAL.search(inner)
                        and _filler_quoted_has_prose(inner)):
                    return None
                return pos + 1, stop
            return None
        if char in "([{":
            closer = {"(": ")", "[": "]", "{": "}"}[char]
            depth = 0
            closed_at = -1
            for index in range(pos, min(len(text), pos + 256)):
                if text[index] in "\r\n":
                    break
                if _at_enclosing_close(text, index, closings):
                    break
                if text[index] == char:
                    depth += 1
                elif text[index] == closer:
                    depth -= 1
                    if depth == 0:
                        closed_at = index
                        break
            if closed_at == -1:
                token_end = pos + 1
                while (token_end < len(text)
                       and not text[token_end].isspace()
                       and text[token_end] not in ",;\"'”’]})>"
                       and not _at_enclosing_close(
                           text, token_end, closings)):
                    if text[token_end] == "\\":
                        run_end = token_end
                        while run_end < len(text) and text[run_end] == "\\":
                            run_end += 1
                        if (run_end < len(text)
                                and text[run_end] in "\"'”’`"):
                            break
                        token_end = run_end
                        continue
                    token_end += 1
                inner = text[pos + 1:token_end]
                if not inner:
                    return None
                if (_POLICY_MEASURE.match(text, pos + 1)
                        or _PASSWORD_MEASURE.match(text, pos + 1)):
                    return None
                if (not _PASSWORD_SIGNAL.search(inner)
                        and _filler_inner_has_prose(inner)):
                    return None
                if char in "[{":
                    return pos, token_end
                return pos + 1, token_end
            index = closed_at
            inner = text[pos + 1:index]
            if (not inner
                    or _REDACTED_VALUE.fullmatch(text, pos, index + 1)
                    or _REDACTED_VALUE.fullmatch(text, pos + 1, index)):
                if (char in "[{" and inner
                        and _REDACTED_VALUE.fullmatch(text, pos, index + 1)):
                    tail_end = _container_tail_end(
                        text, index + 1, stack=stack or None,
                        line_break_run=line_break_run)
                    if (tail_end > index + 1
                            and text[index + 1] not in ")]}"
                            and _marker_span_has_text(
                                text, index + 1, tail_end)
                            and (text[index + 1].isalnum()
                                 or _PASSWORD_SIGNAL.search(
                                     text, index + 1, tail_end))):
                        return pos, tail_end
                return None
            if (_POLICY_MEASURE.match(text, pos + 1)
                    or _PASSWORD_MEASURE.match(text, pos + 1)):
                return None
            if (not _PASSWORD_SIGNAL.search(inner)
                    and _filler_inner_has_prose(inner)):
                return None
            if char in "[{":
                tail_end = _container_tail_end(
                    text, index + 1, stack=stack or None,
                    line_break_run=line_break_run)
                return pos, tail_end
            return pos + 1, index
        word = re.match(r"[A-Za-z]+", text[pos:pos + 64])
        if word and word.group(0).lower() in _FILLER_WORDS:
            pos += word.end()
            tail = re.match(r"['’]s?", text[pos:pos + 4])
            if tail:
                pos += tail.end()
            continue
        if (word and word.group(0).islower()
                and word.group(0).lower() in _LEAD_WORDS
                and re.match(r"[ \t]+(?:is|was|equals?|been|be)\b",
                             text[pos + word.end():pos + word.end() + 24])):
            pos += word.end()
            continue
        token_end = pos
        while (token_end < len(text) and not text[token_end].isspace()
               and text[token_end] not in ",;\"'”’]})>"
               and not _at_enclosing_close(text, token_end, closings)):
            if text[token_end] == "\\":
                run_end = token_end
                while run_end < len(text) and text[run_end] == "\\":
                    run_end += 1
                if (run_end < len(text) and text[run_end] in "\"'”’`"
                        and run_end - token_end == quote_run
                        and quote_run):
                    token_end = run_end - quote_run
                    break
                if quote_run:
                    token_end = run_end
                    continue
                if run_end < len(text) and text[run_end] in "\"'”’`":
                    break
                token_end = run_end
                continue
            token_end += 1
        if token_end <= pos:
            return None
        if (_POLICY_MEASURE.match(text, pos)
                or _PASSWORD_MEASURE.match(text, pos)):
            return None
        candidate_end = _trim_password_punctuation(text, pos, token_end)
        candidate = text[pos:candidate_end]
        if not candidate:
            return None
        if _PASSWORD_SIGNAL.search(candidate):
            return pos, candidate_end
        if spoken:
            return None  # ambiguous bare alphabetic words are prose in 'is'
        if word is None:
            return None
        if re.fullmatch(r"[A-Za-z]+[.,!?;:]*", candidate):
            base = word.group(0)
            if (base.lower() in _PROSE_VALUE_WORDS
                    or base.istitle() or base.isupper()):
                return None
            return pos, pos + len(base)
        if re.fullmatch(r"[a-z]+(?:-[a-z]+)+", candidate):
            if candidate.lower() in _PROSE_VALUE_WORDS:
                return None
            return pos, candidate_end
        return None
    return None


def _password_spans(
    text: str, pattern: re.Pattern[str], *, quoted: bool,
) -> Iterable[_RedactionSpan]:
    # Both passes consume every value, but only emit their own spans. A quote
    # inside a bare password cannot open a wrapper around a later assignment.
    stack: list[str] = []
    stack_runs: list[int] = []
    cursor = 0
    positions: dict[str | int, deque[int]] | None = None
    query_positions: dict[str | int, deque[int]] = defaultdict(deque)
    container_spans: dict[int, dict[int, tuple[int, bool]]] = {}
    brace_depth = _BraceDepth(text)
    validation_budget = 8 * len(text)
    line_starts = [0]
    line_starts.extend(i + 1 for i, ch in enumerate(text) if ch == "\n")
    line_index = 0
    table_cache: dict[int, bool] = {}
    quote_map: dict[tuple[str, int], list[int]] = {}
    for quote_match in _QUOTE_CHARS.finditer(text):
        qindex = quote_match.start()
        scan = qindex
        while scan > 0 and text[scan - 1] == "\\":
            scan -= 1
        raw = qindex - scan
        quote_map.setdefault(
            (text[qindex], raw if raw % 2 else 0), []).append(qindex)
    line_breaks = [i for i, ch in enumerate(text) if ch in "\r\n"]

    def table_at(pos: int) -> bool:
        nonlocal line_index
        while (line_index + 1 < len(line_starts)
               and line_starts[line_index + 1] <= pos):
            line_index += 1
        cached = table_cache.get(line_index)
        if cached is not None:
            return cached
        line_start = line_starts[line_index]
        line_end = (line_starts[line_index + 1] - 1
                    if line_index + 1 < len(line_starts) else len(text))
        line = text[line_start:line_end]
        stripped = line.lstrip(" \t")
        table = (stripped.startswith("|")
                 or bool(_TABLE_LINE_START.search(line))
                 or _has_separator_row(line))
        if not table and line_index > 0:
            previous = text[line_starts[line_index - 1]:line_start - 1]
            table = ("|" in previous and "-" in previous
                     and not (set(previous) - set("|-: \t")))
        table_cache[line_index] = table
        return table
    while match := pattern.search(text, cursor):
        start = match.end()
        _advance_quotes(text, cursor, start, stack, stack_runs)
        quote_run = _enclosing_quote_run(text, match.start(), stack,
                                         stack_runs, quote_map)
        cursor = start
        if match["line"] and ('"' not in stack
                              or (_preceded_by_escape(text, match.start())
                                  and r'\"' not in stack
                                  and _line_escape_run(text, match.start()) <= 2)):
            continue  # a literal backslash sequence is not JSON whitespace
        if start == len(text):
            break
        # Query values are always bare, even when the first byte is an
        # apostrophe. Only the URL's own delimiters can end the parameter.
        query = bool(match["query"])
        key_quote = match["key_quote"]
        if "\\t" in match.group(0):
            sep_end = match.end("sep")
            before_sep = text[match.start():match.start("sep")]
            after_sep = text[sep_end:match.end()]
            if "\\t" in after_sep and "\\t" not in before_sep:
                probe = match.end()
                stop = probe
                while stop < len(text) and not text[stop].isspace() and text[stop] not in ",;":
                    stop += 1
                token = text[probe:stop]
                if not (_PASSWORD_SIGNAL.search(token)
                        or token.startswith(('"', "'", "`", "“", "‘"))):
                    continue  # an escaped tab is a line break, not separator spacing
        if (match["pwd"] == "PWD" and not query
                and _is_shell_cwd(text, start)):
            continue  # shell working directory, not a password
        wrapper_closer = ""
        if not query:
            prefix = text[max(0, match.start() - 64):match.start()]
            if (prefix.rfind("(") > prefix.rfind(")")
                    and prefix.rfind("(") > max(prefix.rfind("\n"),
                                               prefix.rfind("\r"))):
                wrapper_closer = ")"
            while start < len(text) and text[start] in "(<—–。…>":
                if text[start] == ">" and _YAML_BLOCK.match(text, start):
                    break
                if text[start] == "(":
                    wrapper_closer = ")"
                start += 1
                while start < len(text) and text[start] in " \t":
                    start += 1
        if not query and start < len(text) and text[start] in "&!":
            anchor = _YAML_VALUE_PREFIX.match(text, start)
            if anchor is not None:
                start = anchor.end()
        if start == len(text):
            break
        if (not query and match["sep"] in (":", "=")
                and _YAML_BLOCK.match(text, start) is None):
            operator = re.match(
                r"(?:[ \t]*[-–—=*~|<>→]+[ \t]+)+",
                text[start:start + 32])
            if operator is not None:
                after = start + operator.end()
                if after < len(text) and text[after] not in "\r\n":
                    start = after
            annotation_end = _type_annotation_end(text, start)
            if annotation_end == -1:
                stop = len(text)
                if stack:
                    stop = _enclosing_string_limit(
                        text, start, closer=stack[-1],
                        run=stack_runs[-1] if stack_runs else quote_run,
                        quote_map=quote_map, line_breaks=line_breaks)
                else:
                    candidates = [index for index in (
                        text.find("\n", start), text.find("\r", start))
                        if index != -1]
                    if candidates:
                        stop = min(candidates)
                if not quoted and stop > start:
                    yield _RedactionSpan(start, stop)
                    cursor = stop
                continue
            if annotation_end is not None:
                if annotation_end >= len(text):
                    continue  # empty typed assignment carries no value
                start = annotation_end
            else:
                fallback_end = _annotation_equals_end(text, start)
                if fallback_end is not None:
                    start = fallback_end
        cursor = max(cursor, start)
        key_bs = (len(key_quote) - 1 if key_quote and key_quote.startswith("\\")
                  and key_quote[-1] in "\"'”’" else 0)
        layers = key_bs.bit_length() if key_bs else 0
        line_break_run: int | frozenset[int] = quote_run + 1
        if layers:
            line_break_run = frozenset(
                {quote_run + 1} | {1 << k for k in range(1, layers + 1)})
        field_quote = (key_quote if key_bs else
                       key_quote[-1] if key_quote and key_quote[-1] in "\"'”’" else '"')
        opener = ""
        unicode_closing = ""
        if query:
            wrapper = _query_wrapper(text, start, stack, query_positions)
            if wrapper is not None:
                start, end, cursor = wrapper
                if start < end and not _REDACTED_VALUE.fullmatch(text, start, end):
                    yield _RedactionSpan(start, end)
                elif (start == end and quoted and cursor < len(text)
                      and not text[cursor].isspace()
                      and not _REDACTED_VALUE.match(text, cursor)):
                    token_end = _bare_value_end(
                        text, cursor, True, stack, line_break_run)
                    trimmed = _trim_password_punctuation(text, cursor, token_end)
                    if trimmed > cursor:
                        yield _RedactionSpan(cursor, trimmed)
                        cursor = trimmed
                continue
        elif key_bs and text.startswith(key_quote, start):
            opener = key_quote
        elif escaped := _ESCAPED_QUOTE_OPENER.match(text, start):
            opener = escaped.group(0)
        elif unicode_match := _UNICODE_QUOTE_OPENER.match(text, start):
            opener = unicode_match.group(0)
            unicode_closing = (unicode_match.group(1) + "u201"
                               + ("d" if unicode_match.group(2) == "c" else "9"))
        else:
            opener = text[start]
            if opener == "`":
                run = _QUOTE_EVENTS.match(text, start)
                if run:
                    opener = run[0]  # a code-span fence, not one backtick
        escaped_opener = (opener.startswith("\\") and len(opener) > 1
                          and opener[-1] in "\"'”’" and not unicode_closing)
        if opener and (opener in _QUOTE_PAIRS or opener.startswith("`")
                       or escaped_opener or unicode_closing):
            if opener in stack:  # e.g. Mark wrote "my password=" or an empty field
                following = text[start + len(opener):start + len(opener) + 1]
                if (not following or following.isspace()
                        or following in ":;,.!?)]}"):
                    continue  # the surrounding scanner will close this quote
            closing = (unicode_closing if unicode_closing
                       else opener if opener.startswith("`") or escaped_opener
                       else _QUOTE_PAIRS[opener])
            start += len(opener)
            if opener.startswith("``"):
                if positions is None:
                    positions = defaultdict(deque)
                    for event in _QUOTE_EVENTS.finditer(text, start):
                        positions[_fence_key(event[0])].append(event.start())
                end = _fence_end(positions, start, opener, stack)
                if end is None:
                    fence_stop = start
                    token_end = (fence_stop if fence_stop >= len(text)
                                 or text[fence_stop].isspace()
                                 else _bare_value_end(text, fence_stop, query, stack,
                                                      line_break_run))
                    if (token_end > fence_stop
                            and _PASSWORD_SIGNAL.search(text, fence_stop, token_end)):
                        if not quoted:
                            yield _RedactionSpan(fence_stop, token_end)
                        cursor = token_end
                        continue
                    cursor = fence_stop  # unmatched fence, keep scanning for fields
                    continue
            else:
                end = _quoted_value_end(
                    text, start, closing, frozenset(stack),
                    line_break_run=line_break_run)
            cursor = end + len(closing) if text.startswith(closing, end) else end
            if quoted and start == end and cursor < len(text) and not text[cursor].isspace():
                token_end = _bare_value_end(text, cursor, False, stack, line_break_run)
                trimmed = _trim_password_punctuation(text, cursor, token_end)
                if (trimmed > cursor
                        and not _REDACTED_VALUE.match(text, cursor)):
                    yield _RedactionSpan(cursor, trimmed)
                    cursor = trimmed
            if (quoted and start < end
                    and not _REDACTED_VALUE.fullmatch(text, start, end)):
                marker = _REDACTED_VALUE.match(text, start)
                if (marker is None or marker[0][10:-1] != "password"
                        or _marker_span_has_text(text, marker.end(), end)):
                    yield _RedactionSpan(start, end)
            continue

        # A YAML block scalar carries its value on the indented lines below.
        if not query and text[start] in "|>":
            block_end = _yaml_block_end(
                text, start, in_string=('"' in stack or r'\"' in stack))
            if block_end is not None:
                cursor = block_end
                if not quoted:
                    yield _RedactionSpan(start, block_end)
                continue
            if _YAML_BLOCK.match(text, start) is not None:
                continue  # an empty block scalar carries no secret

        # A JSON container is a value of its own kind, like null/true/false:
        # splitting it at its first delimiter leaves invalid JSON behind.
        json_field = (
            not query and not match["spoken"]
            and key_quote is not None and key_quote[-1] in "\"'"
            and match["sep"] == ":"
            and (key_bs > 0 or '"' not in stack)
            and key_quote not in stack
            and not _key_is_indexed(text, match.start())
        )
        in_json_object = (brace_depth.at(match.start()) > 0
                          and '"' not in stack)
        # An existing marker ends at the first punctuation-led tail: the value
        # is already redacted, so `&key=`/`;field` after it is prose.
        marker_value = _REDACTED_VALUE.match(text, start) is not None
        amp_boundary = marker_value or (
            key_bs == 0 and not (in_json_object and json_field))
        container_value = not query and text[start] in "[{"
        if container_value:
            marker = _REDACTED_VALUE.match(text, start)
            enclosing_limit = None
            if stack:
                enclosing_limit = _enclosing_string_limit(
                    text, start, closer=stack[-1],
                    run=stack_runs[-1] if stack_runs else quote_run,
                    quote_map=quote_map, line_breaks=line_breaks)
            # Escaped string contents may include closing brackets. Prefer
            # decoded boundaries, with a raw fallback for quoted prose.
            views = (layers,) if key_bs else ((1, 0) if '"' in stack else (0, 1))
            for span_layer in views:
                spans = container_spans.get(span_layer)
                if spans is None:
                    spans = (_escaped_container_spans(text, span_layer) if span_layer
                             else _raw_container_spans(text))
                    container_spans[span_layer] = spans
                info = spans.get(start)
                if info is not None:
                    break
            end, crossed = info if info is not None else (None, False)
            if (end is not None and enclosing_limit is not None
                    and end > enclosing_limit and quote_run > 0):
                end = None
            if end is None:
                local = _local_container_end(text, start, quote_run=quote_run,
                                             limit=enclosing_limit)
                if local is not None:
                    end = local[0]
            if end is not None and crossed:
                span_len = (end - start) * max(1, span_layer)
                if span_len <= validation_budget:
                    validation_budget -= span_len
                    try:
                        span_text = (_decode_span(text, start, end, span_layer)
                                     if span_layer else text[start:end])
                        try:
                            json.loads(span_text)
                        except ValueError:
                            ast.literal_eval(span_text)
                    except (ValueError, SyntaxError, RecursionError):
                        end = None
            if (end is None and not json_field and not key_bs
                    and text[start] not in "[{"):
                cursor = _bare_value_end(text, start, query, stack,
                                         quote_run + 1)
                if quoted:
                    continue
                end = cursor
                if text[start] not in "[{":
                    end = _trim_password_punctuation(text, start, cursor)
                else:
                    while end > start and text[end - 1] in ".,;:!?":
                        end -= 1
                if end > start:
                    yield _RedactionSpan(start, end)
                continue
            if end is None:
                # to the end of the line, or of the enclosing string.
                stop = start
                in_string = '"' in stack or r'\"' in stack
                closing = stack[-1] if stack else ""
                while stop < len(text) and text[stop] not in "\r\n":
                    if wrapper_closer and text[stop] == wrapper_closer:
                        probe = stop + 1
                        while (probe < len(text)
                               and text[probe] not in "\r\n \t"
                               and text[probe] != wrapper_closer):
                            probe += 1
                        if not (probe < len(text)
                                and text[probe] == wrapper_closer):
                            break
                    if (closing and closing in "'`”’"
                            and text.startswith(closing, stop)
                            and not _preceded_by_escape(text, stop)):
                        break
                    if closing and set(closing) == {"`"} and text.startswith(closing, stop):
                        break
                    if text[stop] == "\\":
                        run_end = stop
                        while run_end < len(text) and text[run_end] == "\\":
                            run_end += 1
                        run_len = run_end - stop
                        if (quote_run and run_end < len(text)
                                and text[run_end] in "\"'”’"
                                and run_len == quote_run):
                            break  # closing escaped-string delimiter
                        if ((in_string or layers > 0)
                                and _line_break_matches(run_len, line_break_run)
                                and run_end < len(text)
                                and text[run_end] in "nrt"
                                and not _preceded_by_escape(text, stop)):
                            break  # decoded line break in a JSON string
                        if (run_end < len(text)
                                and text[run_end] in "\"'”’"):
                            stop = run_end + 1
                        else:
                            stop = run_end
                        continue
                    if (in_string and text[stop] == '"'
                            and not _preceded_by_escape(text, stop)):
                        break
                    stop += 1
                end = stop
            else:
                tail_end = _container_tail_end(
                    text, end, escaped=key_bs > 0,
                    amp_boundary=amp_boundary or marker is not None,
                    json_container=(
                        False if marker is not None
                        else (in_json_object or json_field)),
                    table=table_at(start), braces_boundary=json_field,
                    stack=stack, quote_run=quote_run,
                    line_break_run=line_break_run)
                protected_tail = False
                if (marker is None and end < len(text)
                        and text[end] in " \t"):
                    segment = re.split(r"[,}\"'\r\n]",
                                       text[end:end + 80], maxsplit=1)[0]
                    protected_tail = bool(re.search(
                        r"(?<!\w)[A-Z][A-Za-z0-9]*(?!\w)", segment))
                if (json_field and tail_end == end
                        and not protected_tail):
                    look = end
                    while look < len(text) and text[look] in " \t":
                        look += 1
                    if (look < len(text)
                            and text[look] not in ",}]:\r\n\\`&;"
                            and (marker is None
                                 or _marker_json_continues(
                                     text, end, braces=in_json_object))):
                        tail_end = max(
                            tail_end, _json_value_end(text, end, stack))
                if tail_end > end:
                    if (marker is not None
                            and ((wrapper_closer
                                  and text[end] == wrapper_closer)
                                 or (not text[end].isalnum()
                                     and not _PASSWORD_SIGNAL.search(
                                         text, end, tail_end)))):
                        tail_end = end
                    else:
                        end = tail_end
            cursor = max(end, start + 1)
            if _REDACTED_VALUE.fullmatch(text, start, end):
                continue
            if not quoted and start < end:
                yield _RedactionSpan(start, end, field_quote if json_field else "")
            continue

        if not quoted and query:
            marker = _REDACTED_VALUE.match(text, start)
            if marker is not None and marker[0][10:-1] == "password":
                scanned = _bare_value_end(text, start, query, stack,
                                          line_break_run)
                trimmed = _trim_password_punctuation(text, start, scanned)
                # An attached token is secret material; after a separator a
                # bare alphabetic tail is prose (`[REDACTED:password],then`).
                if (trimmed <= marker.end()
                        or (not text[marker.end()].isalnum()
                            and not _PASSWORD_SIGNAL.search(
                                text, marker.end(), trimmed))):
                    cursor = max(marker.end(), scanned)
                    continue
        json_object_key = (key_quote is not None and '"' not in stack
                           and _key_after_object_sep(text, match.start(), key_quote)
                           and brace_depth.at(match.start()) > 0)
        unclosed_query_container = False
        query_container_end: int | None = None
        if (query and text[start] in "[{"
                and _REDACTED_VALUE.match(text, start) is None):
            spans = container_spans.get(0)
            if spans is None:
                spans = _raw_container_spans(text)
                container_spans[0] = spans
            info = spans.get(start)
            limit = None
            if stack:
                limit = _enclosing_string_limit(
                    text, start, closer=stack[-1],
                    run=stack_runs[-1] if stack_runs else quote_run,
                    quote_map=quote_map, line_breaks=line_breaks)
            if (info is not None and limit is not None
                    and info[0] is not None and info[0] > limit):
                info = None
            if info is None or info[0] is None:
                local = _local_container_end(
                    text, start, quote_run=quote_run, limit=limit)
                if local is not None:
                    query_container_end = local[0]
                else:
                    unclosed_query_container = True
            elif info[1]:
                unclosed_query_container = True
            else:
                query_container_end = info[0]
        if unclosed_query_container:
            cursor = limit if limit is not None else len(text)
            for delim in "&#\r\n":
                found = text.find(delim, start, cursor)
                if found != -1 and found < cursor:
                    cursor = found
            pos = start
            while pos < cursor:
                if text[pos] not in " \t":
                    pos += 1
                    continue
                probe = pos
                while probe < cursor and text[probe] in " \t":
                    probe += 1
                if probe >= cursor or text[probe] not in "\"'`”’{[:":
                    cursor = pos
                    break
                pos = probe
        elif query_container_end is not None:
            # A query value runs to its terminator; the container is one part.
            bound = limit if limit is not None else len(text)
            stop = _QUERY_TAIL_STOP.search(text, query_container_end, bound)
            tail_end = stop.start() if stop is not None else bound
            if '"' in stack:
                tail_end = min(
                    tail_end,
                    _bare_value_end(text, query_container_end, query, stack,
                                    line_break_run))
            if tail_end > query_container_end:
                tail_end = _trim_password_punctuation(
                    text, query_container_end, tail_end)
            cursor = max(query_container_end, tail_end)
        else:
            cursor = (_escaped_bare_value_end(text, start, layers)
                      if key_bs and not json_object_key
                      and (json_field or _key_is_indexed(text, match.start()))
                      else _json_value_end(text, start, stack,
                                           break_ampersand=key_bs > 0)
                      if json_field and json_object_key
                      else _bare_value_end(text, start, query, stack,
                                           line_break_run))
        if quoted:
            continue
        if not query and "[REDACTED:connection_url]" in text[start:cursor]:
            continue  # preserve the URL receipt already recorded for this value
        # Preserve trailing punctuation without replaying it as an opener.
        # An actual enclosing quote is already outside the consumed span.
        if ((unclosed_query_container or query_container_end is not None)
                or (text.startswith("${", start) and cursor > start
                    and text[cursor - 1] == "}")):
            end = cursor
        else:
            end = _trim_password_punctuation(text, start, cursor)
        for unicode_end in ("u201d", "u2019"):
            if text[max(start, end - len(unicode_end)):end] == unicode_end:
                pos = end - len(unicode_end)
                run = 0
                while pos > start and text[pos - 1] == "\\":
                    run += 1
                    pos -= 1
                if run:
                    end = pos
                break
        if wrapper_closer:
            tail = end
            while tail > start and text[tail - 1] in "!?.:;,":
                tail -= 1
            if tail > start and text[tail - 1] == wrapper_closer:
                end = tail - 1
        if start == end:
            continue
        # A marker's closing bracket is stripped as punctuation. Only spare a
        # whole marker, never a vendor token followed by a password suffix.
        marker = _REDACTED_VALUE.match(text, start)
        if marker is not None and (cursor == marker.end() or end == marker.end()
                                   or _REDACTED_VALUE.fullmatch(text, start, end + 1)):
            continue
        if match["spoken"]:
            if not (_PASSWORD_SIGNAL.search(text, start, end)
                    or _REDACTED_VALUE.match(text, start)):
                base_word = re.match(r"[A-Za-z]+", text[start:end])
                if (base_word is not None
                        and base_word.group(0).lower() in _FILLER_WORDS):
                    candidate = _filler_secret_span(
                        text, end, spoken=True, stack=stack,
                        line_break_run=line_break_run, quote_run=quote_run)
                    if candidate is not None:
                        yield _RedactionSpan(*candidate)
                        cursor = max(cursor, candidate[1])
                continue
            if _PASSWORD_MEASURE.match(text, start):
                continue
        elif not query and text[start:end] in (
                "null", "true", "false", "None", "True", "False"):
            continue
        elif (not query and not _REDACTED_VALUE.match(text, start)
              and not _key_is_indexed(text, match.start())):
            if _POLICY_MEASURE.match(text, start):
                continue
            whole = text[start:end]
            simple_word = bool(re.fullmatch(
                r"[A-Za-z]+(?:['’][A-Za-z]+)?[.,!?;:]*", whole))
            base_match = re.match(r"[A-Za-z]+", whole)
            base_token = base_match.group(0) if base_match else ""
            at_word_end = (end >= len(text)
                           or text[end].isspace()
                           or text[end] in ",.!?)]}")
            if (simple_word and at_word_end
                    and not _PASSWORD_SIGNAL.search(whole)):
                if base_token.lower() in _FILLER_WORDS:
                    candidate = _filler_secret_span(
                        text, end, stack=stack,
                        line_break_run=line_break_run, quote_run=quote_run)
                    if candidate is not None:
                        yield _RedactionSpan(*candidate)
                        cursor = max(cursor, candidate[1])
                    continue
                lead_end = (_filler_lead_ahead(text, end)
                            if base_token.islower() else 0)
                if lead_end:
                    candidate = _filler_secret_span(
                        text, lead_end, spoken=False, stack=stack,
                        line_break_run=line_break_run, quote_run=quote_run)
                    if (candidate is not None
                            and _lead_candidate_is_secret(
                                text, candidate[0], candidate[1])):
                        yield _RedactionSpan(*candidate)
                        cursor = max(cursor, candidate[1])
                        continue
                    if _lead_has_value(text, lead_end):
                        continue
                dosage = re.match(
                    r"[ \t]*,?[ \t]*(?:\([ \t]*\d+(?:\.\d+)?\s*"
                    r"(?:mg|mcg|g|ml|units?|tablets?|capsules?)[ \t]*\)"
                    r"|\d+(?:\.\d+)?\s*"
                    r"(?:mg|mcg|g|ml|units?|tablets?|capsules?)\b"
                    r"|BP[ \t]*:?[ \t]*\d+[ \t]*/[ \t]*\d+)",
                    text[end:end + 40], re.IGNORECASE)
                if (base_token.istitle() or base_token.isupper()
                        or base_token.lower() in _PROSE_VALUE_WORDS
                        or dosage is not None):
                    continue
        # A number in a JSON field must become a JSON string. Plain-text
        # assignments and numbers inside an existing string need no quotes.
        json_number = json_field and _JSON_NUMBER.fullmatch(text, start, end) is not None
        yield _RedactionSpan(start, end, field_quote if json_number else "")


def _replace_spans(
    text: str, spans: Iterable[_RedactionSpan], marker: str,
) -> tuple[str, int]:
    """Count only actual replacements. A candidate may be prose or an empty field."""
    parts = []
    cursor = count = 0
    for span in spans:
        wrapped = f'{span.quote}{marker}{span.quote}' if span.quote else marker
        if text[span.start:span.end] == wrapped:
            continue  # already identical: an edit, not a replacement
        parts.extend((text[cursor:span.start], wrapped))
        cursor, count = span.end, count + 1
    if not count:
        return text, 0
    parts.append(text[cursor:])
    return "".join(parts), count


# A rule either substitutes its whole match or selects the spans to replace.
_SpanSelector = Callable[[str, re.Pattern[str]], Iterable[_RedactionSpan]]

#: ``(kind, pattern, replacement)`` — ordered, and the ORDER IS LOAD-BEARING.
_SECRET_SHAPES: tuple[tuple[str, re.Pattern[str], str | _SpanSelector], ...] = (
    # ── Tortoise's OWN minted credentials ───────────────────────────────────
    # FIRST, for the same reason `sk-ant-` precedes the generic `sk-`: these are
    # the narrowest anchors in the table, so they must win the label when a
    # value is also reachable by a broader rule (a `Bearer oat_…` is matched by
    # the bare-bearer rule too, and the credit belongs here).
    #
    # ⛔ THE BODIES DIFFER PER FAMILY AND THE FLOOR CARRIES A `,` — that comma
    # is the whole fix (#6158). `tortoise/oauth.py::_new_token` is
    # `prefix + secrets.token_urlsafe(32)`, i.e. URL-SAFE BASE64-ish text
    # (mixed case, `-`, `_`, exactly 43 chars after `.rstrip("=")`), so the
    # `[0-9a-f]{32}` body used for the API-key shapes CANNOT match it. `st_` is
    # minted by `token_hex(32)` — SIXTY-FOUR lowercase hex, twice the API-key
    # width — so the `,` is required. ⚠️ A fixed `{32}` does NOT truncate: with a
    # boundary lookahead it matches NOTHING on a longer body (the greedy 32 is
    # followed by another hex character, the lookahead fails, there is no shorter
    # alternative), so the WHOLE credential survives. Remove the lookahead
    # instead and only the tail survives. Both leak; the first is the wider one.
    # Measured in review against a real 64-hex `st_`.
    #
    # ⛔ `ct_` IS A CLIENT ID, NOT A SECRET — INCLUDED DELIBERATELY. Redacting a
    # non-secret is the safe direction; omitting a rule is not. ⚠️ The guard DOES
    # carry a non-secret list (`_NON_SECRET_PREFIXES`), so "it would force an
    # exemption list" was wrong — the asymmetry is the whole reason.
    #
    # ⛔ THE TRAILING LOOKAHEAD CLASS IS THE BODY CLASS MINUS ITS OWN
    # CHARACTERS, WHICH IS WHAT KEEPS THIS LINEAR. For the `oat_`/`ort_`/`ct_`/
    # `cs_` family the body is `[A-Za-z0-9_-]` and the lookahead is
    # `[A-Za-z0-9]` — a subset — so after a greedy body match the next character
    # can never be alnum and the lookahead succeeds on the FIRST try (no
    # backtracking). The `st_` body is `[0-9a-f]` only, so its lookahead
    # excludes hex rather than alnum: with an alnum lookahead a body followed
    # by a non-hex letter (`st_…g`) would backtrack one character at a time and
    # scan quadratically — the failure mode #4911 was fixed for.
    # ⚠️ RECORDED RESIDUALS for these families, so they are not mistaken for
    # coverage: (1) a value SPLIT by a newline matches nothing — the `jwt` rule
    # carries `\s*` because long tokens wrap, and these get no equivalent, having
    # no internal delimiter; (2) a body followed by `_suffix` or `-prod-2` has
    # those swallowed too (the safe direction); (3) `_has_a_rule` in the guard
    # tests `value=<token> end`, so it does not exercise the boundary lookahead at
    # all — narrowing a lookahead is undetectable there.
    # ⛔ THE TENANT API KEY — the product's PRIMARY credential, and the one the
    # first cut of the guard could NOT see: it is `f"tt_{uuid.uuid4().hex}"`, so
    # it names none of the token helpers, and `tortoise/sdk.py` (which mints the
    # same key) was not in the scanned module list. The guard certified coverage
    # it did not have (found in review). Body is `uuid4().hex` — 32 lowercase
    # hex — and the `{32,}` floor with a HEX-only lookahead keeps the scan linear
    # while making a surviving suffix impossible.
    # ⛔ PR #6096 CARRIES A MATERIALLY WEAKER RULE FOR THE SAME KIND, so the
    # de-dup DIRECTION matters. #6096 uses `{32}` with an ALNUM lookahead
    # (`[0-9a-f]{32}(?![A-Za-z0-9])`), which FAILS THE WHOLE MATCH on any body
    # LONGER than 32 characters — measured from 33 hex upward, not only 65+: the
    # greedy 32 is followed by an alnum, the lookahead fails,
    # and there is no shorter alternative — so it cannot redact the 64-hex `tt_`
    # key the Supabase Edge provisioner mints (`supabase/functions/
    # tenant-provision/index.ts`, the width `_edge_tt_body_width()` reads).
    # Whichever lands second must keep THIS rule (`{32,}` + the HEX-only
    # lookahead) and drop the other copy; taking #6096's direction instead leaves
    # the deployed Edge key in cleartext with `capture_redactions: 0`.
    ("tortoise_api_key",
     re.compile(r"(?<![A-Za-z0-9])(?:tt|tk)_[0-9a-f]{32,}(?![0-9a-f])"),
     _REDACTION_VALUE.format(kind="tortoise_api_key")),
    ("tortoise_oauth_access_token",
     re.compile(r"(?<![A-Za-z0-9])oat_[A-Za-z0-9_-]{43,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="tortoise_oauth_access_token")),
    ("tortoise_oauth_refresh_token",
     re.compile(r"(?<![A-Za-z0-9])ort_[A-Za-z0-9_-]{43,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="tortoise_oauth_refresh_token")),
    ("tortoise_oauth_client_id",
     re.compile(r"(?<![A-Za-z0-9])ct_[A-Za-z0-9_-]{43,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="tortoise_oauth_client_id")),
    # ⛔ `cs_` MUST NOT SWALLOW STRIPE'S CHECKOUT-SESSION IDS. Stripe mints
    # `cs_test_…`/`cs_live_…`, and this rule's body class matches them happily,
    # so without the exclusion a third-party Stripe id in a checkout URL was
    # recorded as `tortoise_oauth_client_secret` — a WRONG attribution, which is
    # worse than no match (found in review: one real hit in a 615-transcript
    # scan). The negation is on the SEGMENT, not the body: Tortoise's body is 43
    # RANDOM url-safe characters, so it cannot begin `test_`/`live_` except by
    # coincidence.
    ("tortoise_oauth_client_secret",
     re.compile(r"(?<![A-Za-z0-9])cs_(?!(?:test|live)_)[A-Za-z0-9_-]{43,}"
                r"(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="tortoise_oauth_client_secret")),
    # ⛔ CASE-INSENSITIVE, because the PRODUCT ACCEPTS IT CASE-INSENSITIVELY.
    # `hosted_api.py` lowercases a user-entered signup token BEFORE the format
    # gate (`signup_token.lower()` then `_SIGNUP_TOKEN_RE`) — explicitly so that
    # "a copy-pasted token with uppercase hex must resolve to the same org". So
    # `ST_<UPPER HEX>` is a fully valid recovery credential, and a lowercase-only
    # rule stored it verbatim: the #6158 failure mode, one case-flip from the
    # covered form (found in review). No other family gets `(?i)`: `tt_`/`tk_`
    # are hashed raw with no lowering, so an uppercased one is not a credential
    # and widening those would only over-redact.
    ("tortoise_signup_token",
     re.compile(r"(?i)(?<![A-Za-z0-9])st_[0-9a-f]{64,}(?![0-9a-f])"),
     _REDACTION_VALUE.format(kind="tortoise_signup_token")),
    # PEM private-key blocks (RSA / EC / OPENSSH / PKCS#8 / encrypted, and the
    # ssh.com / DH label families — hence the wider label class). The whole
    # block goes — a body-less key header is not usable provenance.
    #
    # ⛔ ONE RULE, NOT TWO, AND THE `|\Z` IS LOAD-BEARING. A header whose END
    # line is absent (deleted — a one-keystroke bypass — or cut off past the
    # end of the text) must still be redacted, or the whole control is
    # bypassable by whoever pastes the key. Splitting that into a second greedy
    # rule made the FIRST rule fail from every header before the second ran:
    # O(headers × text) — 40-96 ms on one 5,000-char adversarial turn (#5296).
    # Folding it into the alternation makes every match consume to its own END
    # or the end of the text, so the scan resumes after it and the total work is
    # linear in the text. The cost of the fail-closed branch is over-redaction
    # (everything from the dangling header onward), which is the safe direction
    # and is visible in the marker.
    #
    # ⛔ THE LABEL CLASS IS BOUNDED ({0,40}) FOR THE SAME REASON — it was
    # unbounded until cycle 2 measured it (#4911). An unbounded label class in
    # front of a REQUIRED ``PRIVATE KEY-----`` suffix is quadratic whenever the
    # suffix is absent: at every ``-----BEGIN `` the class consumes the whole
    # tail and then backtracks looking for the suffix (measured on
    # ``("-----BEGIN "*n)``: 0.018 s @11k → 0.242 s @22k → 1.276 s @44k →
    # 5.752 s @88k — 4.4 s for 88 k chars). Bounding it caps each candidate at
    # 40 characters, which is linear (0.0024 s for the same 88 k input). Real
    # PEM labels are short — ``RSA``, ``EC``, ``OPENSSH``, ``DSA``, ``ENCRYPTED``,
    # ``PRIVATE KEY`` — so 40 is generous; a "label" longer than that is not one
    # we can recognise anyway.
    # ⛔ TWO SHAPES THE FIRST CUT MISSED, both real pastes (found in review):
    # a PGP key block, whose label is `PGP PRIVATE KEY BLOCK` — it does not END
    # in `PRIVATE KEY`, so the required suffix never matched and the whole block
    # was stored verbatim; and the LOWERCASE form an OpenSSL config or a
    # re-encoded PEM uses (`-----begin rsa private key-----`). The optional
    # `(?: BLOCK)?` and the case-insensitive flag are constant-cost, so the
    # linearity argument above is unchanged (the bounded `{0,40}` label class,
    # not the suffix, is what makes it linear).
    ("private_key",
     re.compile(r"(?i)-----BEGIN [A-Za-z0-9 ._-]{0,40}PRIVATE KEY(?: BLOCK)?-----"
                r"[\s\S]*?"
                r"(?:-----END [A-Za-z0-9 ._-]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)"),
     _REDACTION_VALUE.format(kind="private_key")),
    # Match quoted assignments before _SK_TAIL can consume a closing quote.
    ("password", _PASSWORD_FIELD, partial(_password_spans, quoted=True)),
    # Anthropic — BEFORE the generic `sk-` (see the ordering rule above).
    ("anthropic_api_key",
     re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{20,}" + _SK_TAIL
                + r"(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="anthropic_api_key")),
    # OpenAI / OpenRouter. The lookbehind is LOAD-BEARING: `disk-…`, `risk-…`
    # and `task-…` all contain the substring `sk-` (the measured #4911 false
    # positive) and are excluded because their `sk-` is INSIDE a word. The body
    # floor of 40 is load-bearing too: at 20, an ordinary engineering sentence
    # matched (`sk-learn-pipeline-version-2`), while every real OpenAI/
    # OpenRouter body after `sk-`/`sk-proj-` is 48+. It is NOT a floor for the
    # whole `sk-` family — DeepSeek's 32-char form is the separate rule below.
    #
    # ⛔ ORDERED BEFORE `deepseek_api_key` so the WIDE body class gets the first
    # refusal (#5470). The deepseek body excludes `-`/`_`; tried first, it could
    # match a 32-char PREFIX of a longer `sk-` token and replace only that,
    # leaving the tail in cleartext while the count reported a redaction — the
    # false-assurance class the module header warns about. The generic rule's
    # 40-char floor cannot match a real 32-char DeepSeek key, so the reorder
    # costs no DeepSeek coverage. ``_SK_TAIL`` (the block above the table) then
    # takes the sub-40 case (``sk-<32>-A``, the shape the removed filler rule
    # existed for) as well as every non-body separator the filler never covered.
    ("openai_api_key",
     re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{40,}" + _SK_TAIL
                + r"(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="openai_api_key")),
    # DeepSeek — the body is EXACTLY 32 LOWERCASE alnum characters, which sits
    # BELOW the generic `sk-` rule's 40 floor, so without this rule a pasted
    # DeepSeek key was stored verbatim with `capture_redactions: 0` (found in
    # review). This is the repo's OWN default extractor provider
    # (`_SESSION_LLM_PROVIDER_PRIORITY`), so the shape reaches its transcripts
    # routinely. A DEDICATED lowercase-only rule is what makes the short floor
    # safe where lowering the generic one is not: the measured prose false
    # positive `sk-learn-pipeline-version-2` carries hyphens inside its body,
    # so `[a-z0-9]{32,}` cannot match it.
    #
    # ⛔ IT MUST NOT RUN BEFORE THE GENERIC RULE (#5470). Its body class stops
    # at `-`/`_` and its `(?![A-Za-z0-9])` terminator ACCEPTS them, so on its
    # own it matches a 32-char PREFIX of a longer `sk-` token and — because the
    # `sk-` anchor is then gone — the generic rule can no longer see the rest,
    # leaving the tail in the graph while `capture_redactions` reports a
    # redaction (the false-assurance class the module header warns about).
    # Running the generic rule FIRST fixes the span: it consumes every
    # ≥40-char `sk-` token WHOLE, and this rule then only ever sees bodies the
    # generic floor cannot reach (a real DeepSeek key is exactly 32). ORDERING,
    # not a narrowed terminator, is the fix: tightening the terminator to
    # `(?![A-Za-z0-9_-])` was the other candidate and it REGRESSES recall — a
    # real 32-char key glued to `_suffix` then matches nothing at all (pinned by
    # `test_a_credential_touching_a_word_character_is_still_redacted`).
    # ``_SK_TAIL`` then consumes the separable tail — `-`/`_` AND every other
    # non-body separator — before this rule's run could be claimed alone; it
    # subsumes the separate filler rule that covered only `-`/`_`.
    ("deepseek_api_key",
     re.compile(r"(?<![A-Za-z0-9])sk-[a-z0-9]{32,}" + _SK_TAIL
                + r"(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="deepseek_api_key")),
    # Supabase secret key (the ``sb_secret_`` form; ``sb_publishable_`` is public
    # by design and is deliberately left alone). This repo IS a Supabase-backed
    # product, so this shape reaches transcripts routinely.
    ("supabase_secret_key",
     re.compile(r"(?<![A-Za-z0-9])(?:sb_secret_|sbp_)[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="supabase_secret_key")),
    # GitLab PAT (``glpat-``), npm (``npm_`` + 36), HuggingFace (``hf_``) —
    # vendor-anchored shapes of exactly the same class as the rest of the table,
    # and all three appear in agent transcripts (CI setup, model downloads).
    ("gitlab_token",
     re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="gitlab_token")),
    ("npm_token",
     re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="npm_token")),
    ("huggingface_token",
     re.compile(r"(?<![A-Za-z0-9])(?:hf_|api_org_)[A-Za-z0-9]{34,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="huggingface_token")),
    # TypeSafe / Jev — the REAL vendor's key: `apikey_<36 hex>_<64 hex>` (measured
    # 2026-10-26 against a console-minted key at console.typesafe.ai). A SEPARATE
    # kind from `jev_api_key` below on purpose: the two credentials retire on
    # different schedules, and old transcripts keep matching the lookalike host's.
    # The prefix and the hex body accept EITHER case deliberately — a rule that
    # matches only the case it happened to see fails OPEN on the next mint, and a
    # leaked credential cannot be un-leaked. Prose is spared by the 24-hex FLOOR
    # and by the non-body character that ends a short run, NOT by case.
    # ⛔ THE TRAILING LOOKAHEAD IS THE BODY CLASS MINUS ITS OWN CHARACTERS — this
    # table's header invariant, and the reason the scan stays linear. It is INERT
    # here (the quantifiers are greedy over that same class, so the next character
    # is non-hex by definition) and is kept as the invariant, not credited with
    # closing anything. What LEAKS if it is widened to ALNUM is the SECOND SEGMENT:
    # the match backtracks to the segment-1-only alternative and the count still
    # reads 1, which is the worse failure because the record looks redacted.
    # `\s*` sits at the TWO TOKEN BOUNDARIES — after the prefix and around the
    # separator — and nowhere else: a wrap at either one defeats the anchor literal
    # or the separator outright, so both are tolerated, and neither is a licence to
    # let whitespace into the body.
    # ⛔ THREE WIDENINGS ARE REFUSED, each measured — do not "helpfully" undo them:
    # whitespace INSIDE a hex segment (the match then crosses into following text
    # that begins with a hex character: 100 matches over a 200-unit prose family);
    # any bounded body class, on either segment (a greedy class with no shorter
    # alternative matches NOTHING past its ceiling — a FIRST-segment ceiling below
    # the mint's width leaks the key WHOLE, a TAIL ceiling leaks the segment it
    # bounds with the count still reading 1); and a case-sensitive prefix (an
    # uppercase mint then leaks with the count at 0).
    # Everything else — the split shapes, the escaped `\n`, the tail-absent form,
    # the 24/8 floors — is asserted in
    # `test_the_typesafe_rule_is_pinned_at_its_measured_shape` rather than narrated
    # here, because a narrative of it goes stale the moment one shape changes.
    ("typesafe_api_key",
     re.compile(r"(?<![A-Za-z0-9])(?i:apikey_)\s*[0-9a-fA-F]{24,}"
                r"(?:\s*_\s*[0-9a-fA-F]{8,})?"
                r"(?![0-9a-fA-F])"),
     _REDACTION_VALUE.format(kind="typesafe_api_key")),
    # The LOOKALIKE HOST's key (`jv_live_…`, `jv_test_…`) — `jevtypesafeai.com`, which
    # the fleet billed against until 2026-10-26 (tortoise#7864). The vendor moved, the
    # LEAK did not: these values sit in transcripts and graph nodes captured while that
    # host was in use, so dropping this rule would un-redact credentials already exposed.
    ("jev_api_key",
     re.compile(r"(?<![A-Za-z0-9])jv_(?:live|test)_[A-Za-z0-9_-]{8,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="jev_api_key")),
    # GitHub — classic tokens (`ghp_`/`gho_`/`ghs_`/`ghr_`/`ghu_`) and the
    # fine-grained `github_pat_` form (same credential class, same vendor).
    ("github_token",
     re.compile(r"(?<![A-Za-z0-9])gh[porsu]_[A-Za-z0-9]{36,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="github_token")),
    ("github_token",
     re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{50,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="github_token")),
    ("aws_access_key_id",
     re.compile(r"(?<![A-Za-z0-9])(?:A3T[A-Z0-9]|AKIA|ASIA|ABIA|ACCA)"
                r"[A-Z2-7]{16}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="aws_access_key_id")),
    # The pair's OTHER half — a context-anchored rule, like the two
    # ``bearer_token`` entries below (see the module header): 40 base64 chars
    # with no vendor prefix, so the literal parameter name is the anchor and the
    # NAME is kept for diagnosis.
    # ⛔ The optional closing quote between the name and the separator is
    # LOAD-BEARING: in JSON/YAML the quote sits exactly there
    # (``"aws_secret_access_key": "…"``), and without it that form — the form a
    # pasted config actually has — stored the 40-char secret verbatim. The body
    # is ``{40,}`` so a longer value cannot leave a suffix in cleartext after the
    # first 40 characters are replaced.
    ("aws_secret_access_key",
     re.compile(r"(?i)(aws_secret_access_key['\"]?\s*[=:]\s*['\"]?)"
                r"([A-Za-z0-9/+=]{40,})"),
     r"\g<1>" + _REDACTION_VALUE.format(kind="aws_secret_access_key")),
    # Google API keys.
    ("google_api_key",
     re.compile(r"(?<![A-Za-z0-9])AIza[\w-]{35,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="google_api_key")),
    # ⛔ A PASSWORD-BEARING CONNECTION URL — defined above with its three
    # removed revisions; registered LAST, at the end of the table (see the
    # entry there for why the position is load-bearing).

    # Slack (bot/user/app/refresh/workflow tokens) — ``xox[baprs]-`` covers the
    # bot/user/app forms, plus the app-level ``xapp-1-…`` and the config
    # access/refresh ``xoxe[-.]…`` forms (the same credential class, and the
    # formats the gitleaks defaults carry).
    ("slack_token",
     re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="slack_token")),
    ("slack_token",
     re.compile(r"(?<![A-Za-z0-9])xapp-\d-[A-Z0-9]+-\d+-[A-Za-z0-9]+(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="slack_token")),
    ("slack_token",
     re.compile(r"(?<![A-Za-z0-9])xoxe[.-][A-Za-z0-9.-]{10,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="slack_token")),
    # Slack incoming-webhook URL — the LAST path segment IS the credential.
    # ⛔ ALL THREE webhook families, not just `/services/`: a Slack app that
    # posts without an incoming-webhook URL uses `/workflows/` (Workflow
    # Builder) or `/triggers/` (a trigger URL), and both carry a secret in the
    # final segment. gitleaks' rule covers the triple; matching only one meant
    # the other two shapes — which is what a modern Slack setup actually pastes
    # — reached the graph verbatim.
    ("slack_webhook_url",
     re.compile(r"(?<![A-Za-z0-9])hooks\.slack\.com/"
                r"(?:services|workflows|triggers)/[A-Za-z0-9/_-]{20,}"),
     _REDACTION_VALUE.format(kind="slack_webhook_url")),
    # Stripe — the secret class this repo already treats as secret in
    # `billing._scrub_secrets`. NOT covered by the `sk-` pattern above: Stripe
    # separates with an underscore (`sk_live_…`), OpenAI with a hyphen.
    # ⛔ `prod` is a real environment alongside `live`/`test` (gitleaks carries
    # the triple); without it a production secret key was stored verbatim.
    ("stripe_secret_key",
     re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_(?:live|test|prod)_[A-Za-z0-9]{16,}"
                r"(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="stripe_secret_key")),
    ("stripe_webhook_secret",
     re.compile(r"(?<![A-Za-z0-9])whsec_[A-Za-z0-9]{16,}(?![A-Za-z0-9])"),
     _REDACTION_VALUE.format(kind="stripe_webhook_secret")),
    # JWT — three base64url segments whose leading bytes decode to `{"` (`eyJ`).
    # This is the Supabase anon/service key shape, and the shape of any OAuth
    # id/access token that reaches a transcript. ``\s*`` around the separators
    # is deliberate: a JWT is long enough that editors and terminals WRAP it,
    # and the sentence segmenter the session transcript runs through splits on
    # the dots — without it both turn one credential into three unmatched
    # fragments whose concatenation is still the key.
    # ⛔ LINEARITY COMES FROM THE BOUNDED FIRST SEGMENT, NOT THE LOOKBEHIND —
    # cycle 2 proved both halves of that the hard way (#4911).
    #
    # The lookbehind must ADMIT ``_`` and ``-``: both are base64url body
    # characters, so a JWT pasted straight after one is a real credential that
    # must be redacted. Cycle 1 excluded them to kill a quadratic scan and
    # thereby STOPPED MATCHING those JWTs — a leak (measured ``pre='_' -> {}``
    # where the pre-change rule gave ``{'jwt': 1}``). Recall is restored here.
    #
    # The quadratic it was trying to kill came from the first segment being
    # UNBOUNDED: in a dotless run every ``eyJ`` candidate possessively consumed
    # the entire remaining run, failed on the absent dot, and the engine retried
    # one character on — O(candidates × text) (0.85 s @55k → 2.83 s @110k →
    # 10.50 s @220k). Bounding that ONE segment caps each candidate at 512
    # characters, which makes the total O(text) however many candidates occur
    # (measured 1.24 s for 1.6 MB of the pathological ``_eyJ``×400 000 input,
    # and the cost tracks the CANDIDATE COUNT, so it is linear in the text).
    # Segments 2-3 stay unbounded: they are reached only after a real dot, so a
    # candidate that scans far consumes text no later candidate re-scans.
    #
    # 512 bounds the HEADER segment. Real JWT headers are base64url JSON — 36
    # chars for ``{"alg","typ"}``, ~60 with ``kid``, and a header carrying a
    # full embedded ``jwk``/``x5c`` can exceed 512; that is a known recall
    # residual, recorded in the scoping doc and pinned by a test, and it is a
    # far narrower miss than dropping every ``-``/``_``-glued token.
    #
    # The possessive quantifiers remain as a third guard (no backtracking
    # *within* a candidate), and the test that was supposed to bind this earlier
    # could not: ``("eyJ"+"A"*10)*n`` has every ``eyJ`` after the first
    # preceded by ``A``, so the lookbehind rejected it before any body work.
    ("jwt",
     re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,512}+"
                r"\s*\.\s*[A-Za-z0-9_-]{10,}+"
                r"\s*\.\s*[A-Za-z0-9_-]{10,}+"),
     _REDACTION_VALUE.format(kind="jwt")),
    # `Authorization: Bearer <token>` — the header NAME is KEPT so the record
    # stays diagnostic; only the credential goes.
    ("bearer_token",
     re.compile(r"(?i)(authorization\s*:\s*bearer\s+)([A-Za-z0-9._\-+/=]{12,})"),
     r"\g<1>" + _REDACTION_VALUE.format(kind="bearer_token")),
    # A bare `Bearer <token>` (no `Authorization:` prefix). The body must be
    # CREDENTIAL-shaped, not merely space-free: the pre-#5471 body (any 24+
    # char ``[A-Za-z0-9._\-+/=]`` span) redacted hyphen/underscore-joined
    # lowercase identifiers (``authentication-middleware-component-v2``,
    # ``token_from_some_config_name``) — normal 24+ char space-free spans in a
    # transcript — destroying captured text and inflating ``capture_redactions``
    # until the count stopped being a signal.
    #
    # The discriminator is the ALPHABET, not an entropy score (which this table
    # deliberately does not ship): a credential body contains an uppercase
    # letter, a ``+``/``/``/``=`` (base64), a hex-only run (hex/UUID keys), or a
    # 24+ char unbroken run with no ``-``/``_`` (base62/base36 keys). A prose slug
    # is instead all-lowercase WORDS joined by ``-``/``_``, so every unbroken run
    # in it is a dictionary word — short. All three signals are what a random
    # token alphabet supplies and a word-joined identifier does not.
    #
    # ⛔ WHAT THE DISCRIMINATOR DOES **NOT** SPARE, stated because the earlier
    # comment claimed prose-safety on a premise no test bound: an identifier that
    # contains ANY uppercase letter is treated as a candidate and redacted, so
    # camelCase/PascalCase names are destroyed and counted —
    # ``bearer OAuth2TokenRefreshMiddleware`` and
    # ``bearer Content-Security-Policy-header`` both become
    # ``bearer [REDACTED:bearer_token]`` (reproduced in review; pinned in
    # ``test_bare_bearer_over_redacts_mixed_case_identifiers``). That is
    # deliberate over-redaction, not a defect to trade away here: a false
    # positive costs a span of text and one count, a false negative leaks a
    # credential, and the two are not symmetric. The all-lowercase prose this
    # fix is FOR is spared; a mixed-case identifier still is not.
    #
    # ⛔ And the second signal reaches further than "uppercase": a >= 24-char run of
    # ONLY hex letters and digits (``.``/``-``/``_`` allowed inside) also marks a
    # candidate, so a lowercase, separator-joined identifier built from hex characters
    # is redacted too — ``bearer deadbeefcafe-deadbeef-cafe-babe`` and
    # ``bearer facade-decade-beaded-cafebabe`` both match. "All-lowercase prose is
    # spared" is therefore not the whole story, and
    # ``test_bare_bearer_does_not_redact_ordinary_identifiers`` cannot bind it (its
    # words use ``g``-``z`` letters, so they are not hex). Read the sparing as
    # "lowercase WORDS", not "lowercase".
    #
    # ⛔ THE BODY CLASS IS GREEDY, and that — not the lookahead — is what keeps
    # a long token from being redacted only as a 24-char prefix. An earlier
    # revision carried a whole-token lookahead here and called it LOAD-BEARING
    # for #5470's failure mode; it was INERT (the greedy ``{24,}`` capture starts
    # at the same position and consumes the maximal class run either way,
    # so removing it changed no span over 9,600 fuzz inputs — re-measured here
    # over 4,000 more, 0 differences). It has been deleted rather than left to
    # be read as verified. The #5470 terminator matters on rules whose body is
    # NOT greedy (the ``sk-`` family); claiming it here was the defect.
    #
    # ⛔ The unbroken-run signal matches a run ANYWHERE in the candidate, not
    # only at its start: its lead-in class INCLUDES ``-``/``_`` so a ≥24-char run
    # sitting after a separator is still seen (``key-<32 hex>``,
    # ``shpat_<32>``, ``x_<32 hex>``). The earlier form (``[A-Za-z0-9.+/=]{24,}``)
    # was anchored at the candidate's first character, so a ``-``/``_`` before the
    # run ended the scan — every one of those shapes was caught by the pre-#5471
    # rule (any 24+ char space-free span) and then STORED VERBATIM here with
    # ``capture_redactions: 0``. The lead-in class must contain ``-``/``_``
    # (a lead-in of ``[A-Za-z0-9.+/=]*`` alone still stops at the separator and
    # misses the same four shapes). The whole-token capture below is unchanged.
    #
    # Known recall residual (documented, not silent): a ≥24-char token that is
    # ALL lowercase, contains a ``g``-``z`` letter (so it is not hex) AND is
    # split by ``-``/``_`` into runs ALL shorter than 24 (a lowercase base62/base36
    # key with separators) is indistinguishable BY SHAPE from a prose slug, so
    # it is not redacted here. The unbroken form of the same key IS caught
    # ANYWHERE in the candidate (the third signal), and the
    # ``Authorization: Bearer …`` rule still catches it in header form; claiming
    # the split form would require the entropy guess the module header rejects,
    # at the cost of re-redacting the prose this fix is for.
    ("bearer_token",
     re.compile(r"(\b(?i:bearer)\s+)"
                r"(?=[A-Za-z0-9._\-+/=]*[A-Z+/=]"
                r"|[0-9a-f._\-]{24,}"
                r"|[A-Za-z0-9._\-+/=]*[A-Za-z0-9+/=]{24,})"
                r"([A-Za-z0-9._\-+/=]{24,})"),
     r"\g<1>" + _REDACTION_VALUE.format(kind="bearer_token")),
    # A credential used as a URL password (``postgres://user:glpat_…@host``,
    # ``…:eyJ…@host``) must keep ITS OWN label, and this rule must not claim the
    # span first — its placeholder gate then declines the marker the specific
    # rule left, so the label is specific and the span is counted once. Placing
    # it before ``jwt``/``private_key``/``bearer_token`` was measured to lose the
    # label: the JWT case came back ``{'connection_url': 1}`` with ``jwt``
    # absent. Pinned by
    # ``test_a_specific_rule_wins_the_label_inside_a_connection_url``.
    ("connection_url", _CONNECTION_URL_RE, _CONNECTION_URL_REPLACEMENT),
    # A URL password can itself contain "password=". Scrub userinfo first.
    ("password", _PASSWORD_FIELD, partial(_password_spans, quoted=False)),
)

#: Necessary-literal prefilter for `_SECRET_SHAPES`, INDEX-ALIGNED with it.
#: Each entry lists lowercase substrings of which AT LEAST ONE must occur in
#: `text.lower()` for that rule's pattern to be able to match. This is a pure
#: SKIP test: a miss proves the rule cannot match, so the rule's own regex —
#: the sole authority on what a credential shape is — is never run. Every hint
#: is a SUPERSET of its rule's anchor (case is ignored; a hint shared by two
#: rules is repeated), so an over-broad hint costs one scan and can only make
#: the scan run, never skip a rule that could have matched. The per-rule regex
#: scan is ~15 ms/MB each (~0.9 s/MB for the whole table), and on real capture
#: transcripts almost no text contains any anchor, so the skip removes the
#: scan for the common case without changing a single match decision (#17745).
#: The module-level assert and zip(strict=True) enforce equal table lengths.
#: tests/test_capture_secret_redaction_4911.py checks alignment, branch
#: redaction, and whether the positive samples require each individual hint.
_SECRET_RULE_HINTS: tuple[tuple[str, ...], ...] = (
    ("tt_", "tk_"),                                   # tortoise_api_key
    ("oat_",),                                         # tortoise_oauth_access_token
    ("ort_",),                                         # tortoise_oauth_refresh_token
    ("ct_",),                                          # tortoise_oauth_client_id
    ("cs_",),                                          # tortoise_oauth_client_secret
    ("st_",),                                          # tortoise_signup_token
    ("private key",),                                  # private_key
    ("password", "passwd", "pwd"),                    # password
    ("sk-ant-",),                                      # anthropic_api_key
    ("sk-",),                                          # openai_api_key
    ("sk-",),                                          # deepseek_api_key
    ("sb_secret_", "sbp_"),                            # supabase_secret_key
    ("glpat-",),                                       # gitlab_token
    ("npm_",),                                         # npm_token
    ("hf_", "api_org_"),                               # huggingface_token
    ("apikey_",),                                      # typesafe_api_key
    ("jv_",),                                          # jev_api_key
    ("ghp_", "gho_", "ghr_", "ghs_", "ghu_"),       # github_token (classic)
    ("github_pat_",),                                  # github_token (fine-grained)
    ("a3t", "akia", "asia", "abia", "acca"),        # aws_access_key_id
    ("aws_secret_access_key",),                        # aws_secret_access_key
    ("aiza",),                                         # google_api_key
    ("xox",),                                          # slack_token (xox*)
    ("xapp-",),                                        # slack_token (xapp)
    ("xoxe",),                                         # slack_token (xoxe)
    ("hooks.slack.com/",),                             # slack_webhook_url
    ("sk_", "rk_"),                                    # stripe_secret_key
    ("whsec_",),                                       # stripe_webhook_secret
    ("eyj",),                                          # jwt
    ("bearer",),                                       # bearer_token (authorization)
    ("bearer",),                                       # bearer_token (bare)
    ("://",),                                          # connection_url
    ("password", "passwd", "pwd"),                    # password (URL userinfo)
)

assert len(_SECRET_RULE_HINTS) == len(_SECRET_SHAPES), (
    "_SECRET_RULE_HINTS must stay index-aligned with _SECRET_SHAPES"
)

#: Python `re.IGNORECASE` folds three non-ASCII characters onto ASCII letters
#: that `str.lower()` does NOT: ``İ`` (U+0130) and ``ı`` (U+0131) onto ``i``,
#: and ``ſ`` (U+017F) onto ``s``. The hint prefilter must fold AT LEAST as
#: widely as `re`'s own case-insensitive matching, or a credential spelled with
#: one of them would skip its rule and leak (found in #18021 review). Translate
#: BEFORE `lower()` so the search copy is a superset of every `(?i)` rule's
#: matching; a case-sensitive rule only pays an extra hit.
_PREFILTER_CASE_MAP = str.maketrans({
    "\u0130": "i", "\u0131": "i", "\u017f": "s",
})


def _prefilter_fold(text: str) -> str:
    """The lowercase search copy the hint prefilter matches against."""
    return text.translate(_PREFILTER_CASE_MAP).lower()

#: Every kind the table can emit — the acceptance surface #4911 requires a test
#: to cover, one sample value per entry. Ordered as the table is applied.
CREDENTIAL_KINDS: tuple[str, ...] = tuple(
    dict.fromkeys(kind for kind, _pattern, _repl in _SECRET_SHAPES)
)


def redact_secrets(text: str) -> tuple[str, dict[str, int]]:
    """Replace anchored credential-shaped spans with ``[REDACTED:<kind>]``.

    Returns ``(redacted, {kind: count})`` — the counts are what the capture path
    records on the Session (``capture_redactions``) so the redaction is visible
    rather than invisible (#4911). Nothing else about the text is touched: a
    non-secret turn is returned byte-identical, and the text around a matched
    span is preserved.

    Idempotent: no rule's anchor GROUP can be satisfied inside a
    ``[REDACTED:<kind>]`` marker, so re-running over already-redacted text
    changes nothing and adds no counts. The reason is the anchor, not the body:
    the ``private_key`` body matches everything (including ``[``/``:``/``]``),
    and the AWS/bearer markers DO contain their anchor keyword but never the
    separator or whitespace that keyword's anchor group requires. That matters
    because the capture path redacts the stored text once for the embedding
    batch and once at the write — the same bytes must come out both times
    (#4194).

    ``password`` and ``connection_url`` (#5326) preserve their surrounding
    context and decline existing markers. The URL rule replaces the PASSWORD
    span of ``scheme://user:password@host``, so
    the scheme, user, host, port, path and query survive and the stored record
    stays diagnostic. Its idempotency is bought the same way — the placeholder
    lookahead declines a password that is already ``[REDACTED:<kind>]``, an
    env reference (``${PGPASSWORD}``) or ``***`` — and it is bought in the
    PATTERN rather than in a replacement callable deliberately: ``re.subn``
    counts MATCHES, so a callable that returned the match unchanged would still
    be counted and would inflate ``capture_redactions`` on the second pass.
    """
    return _redact_secrets(text)


def _redact_secrets(
    text: str, *, preserve_password_span: Callable[[str, int, int], bool] | None = None
) -> tuple[str, dict[str, int]]:
    """Run the shared rules, optionally deferring structural spans to an artifact parser."""
    if not isinstance(text, str):
        # #5472: the contract is ``tuple[str, dict]``, so the first element is
        # ALWAYS a ``str`` — a non-str argument used to be returned unchanged
        # against the annotation, with no error. Coerce and fall through to the
        # scan below: never ``str()``-and-return unscanned (a container's repr
        # can itself carry a credential).
        text = "" if text is None else str(text)
    if not text:
        return text, {}
    counts: dict[str, int] = {}
    out = text
    # The per-rule anchors are checked against the CURRENT text's folded copy —
    # recomputed after a rule rewrites `out`, so a replacement string can never
    # hide a later rule's required literal from its own prefilter.
    lowered = _prefilter_fold(out)
    for (kind, pattern, repl), hints in zip(
            _SECRET_SHAPES, _SECRET_RULE_HINTS, strict=True):
        if hints and not any(hint in lowered for hint in hints):
            continue
        if isinstance(repl, str):
            out, n = pattern.subn(repl, out)
        else:
            spans = repl(out, pattern)
            if kind == "password" and preserve_password_span is not None:
                spans = (
                    span for span in spans if not preserve_password_span(out, span.start, span.end)
                )
            out, n = _replace_spans(out, spans, _REDACTION_VALUE.format(kind=kind))
        if n:
            counts[kind] = counts.get(kind, 0) + n
            lowered = _prefilter_fold(out)
    return out, counts


# ── Outbound URL validation (webhook registration) ────────────────────────

#: The longest accepted webhook URL. Bounded so a registration body cannot
#: smuggle a multi-KB target into a per-dispatch header/body write.
MAX_WEBHOOK_URL_LEN = 2048

#: Hostnames that resolve to the loopback interface (or the cloud metadata
#: endpoint) on the deployments we run on, and that a user could register as a
#: webhook target. `is_global_address` already covers the IP-LITERAL forms;
#: this set covers the NAMES, which are not IP literals and so never reach it.
#: `169.254.169.254` (the GCP/AWS IMDS address) is covered by the IP branch
#: (link-local is not global), and is listed here as a NAME only because
#: `metadata.google.internal` is the name form of the same endpoint.
_BLOCKED_WEBHOOK_HOSTS = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "metadata", "metadata.google.internal", "metadata.goog",
})

#: Suffixes that are never a public webhook target: mDNS, private DNS zones,
#: and the RFC 6761 special-use TLDs (``.test``, ``.invalid``, ``.example``,
#: ``.local``) plus the single-label DNS names a container network uses.
_BLOCKED_WEBHOOK_HOST_SUFFIXES = (
    ".local", ".internal", ".localhost", ".home.arpa", ".test",
    ".invalid", ".example", ".onion",
)


#: The 6to4 relay anycast range (RFC 7526). ``ipaddress.is_global`` still
#: reports it as global, and it is effectively unroutable, so the predicate must
#: not admit it. This constant holds ONLY that range — IPv6 site-local
#: (``fec0::/10``, RFC 3879) is the sibling ``ip.is_site_local`` branch inside
#: :func:`is_global_address`, not a member of this object. Moved here with the
#: predicate from ``cimd`` so the address policy has ONE home.
_IPV4_6TO4_RELAY = ipaddress.ip_network("192.88.99.0/24")


def is_global_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Is ``ip`` a globally routable destination — the ONE address policy?

    Shared by BOTH halves of the webhook SSRF control: the registration-time
    predicate (:func:`validate_webhook_url`, over an IP literal the tenant
    typed) and the connect-time pin (``webhook_delivery._pinned_targets``, over
    the addresses DNS actually answers with — #8103). Reusing the predicate is
    what keeps the two from drifting into two policies: a re-pointed name is
    judged by exactly the rule the literal was.

    It is also the predicate ``cimd.is_public_address`` delegates to (the
    client-id metadata fetcher asked the same question), so an address is
    non-global in one place or nowhere.

    ``is_global`` alone is not enough: ``224.0.0.1`` (multicast), NAT64's
    ``64:ff9b::/96`` and the deprecated 6to4-relay / site-local ranges all
    report ``is_global=True``. An IPv4-mapped IPv6 address is judged by the
    IPv4 address it embeds, so ``::ffff:127.0.0.1`` cannot smuggle a loopback
    target past the check.
    """
    if ip.version == 6:
        mapped = ip.ipv4_mapped
        if mapped is not None:
            ip = mapped
        elif ip.is_site_local:                  # fec0::/10 — RFC 3879
            return False
    if ip.version == 4 and ip in _IPV4_6TO4_RELAY:   # RFC 7526
        return False
    return bool(ip.is_global
                and not ip.is_multicast
                and not ip.is_reserved
                and not ip.is_unspecified)


class AddressRefusal(ValueError):
    """A resolution answer the shared address policy refuses.

    Carries the machine-readable pieces — ``reason``, the ``host``, and (when
    there is one) the offending ``address`` — so each caller keeps its OWN
    sentence. :func:`resolve_global_addresses` owns the algorithm; the wording
    belongs to the caller whose receipt a human reads (#8103).

    Internal carrier: callers translate it (``resolve_webhook_addresses`` into a
    receipt-readable ``ValueError``, ``cimd.public_addresses`` into
    ``CimdError``), so nothing should catch it instead of the translation.
    """

    UNRESOLVED = "unresolved"   # getaddrinfo itself failed
    UNREADABLE = "unreadable"   # an answer that is not an IP address
    NON_GLOBAL = "non-global"   # an answer that is not globally routable
    EMPTY = "empty"             # resolved to nothing at all

    def __init__(self, reason: str, host: str, *, address: str | None = None,
                 detail: str = "") -> None:
        self.reason = reason
        self.host = host
        self.address = address
        self.detail = detail
        super().__init__(f"{reason}: {host}" + (f" {detail}" if detail else ""))


def resolve_global_addresses(
    host: str,
    port: int,
    *,
    resolver=None,
    cap: int | None = None,
) -> tuple[str, ...]:
    """Resolve ``host`` and return its addresses **only if every one passes**
    :func:`is_global_address`.

    THE one resolve-and-refuse loop, shared by both SSRF controls (#8103): the
    webhook connect-time pin (:func:`resolve_webhook_addresses`) and the
    client-id metadata fetch (``cimd.public_addresses``). Sharing the PREDICATE
    was only half of it — the loop around it was copied, and two copies of a
    refusal algorithm drift exactly as two copies of a predicate do (they had
    already disagreed on whether the cap applies before or after validation).
    Callers own their exception TYPE and their SENTENCE by translating
    :class:`AddressRefusal`; owning the algorithm is not owning the wording.

    A MIXED answer (public v4 beside private v6) is refused WHOLE rather than
    filtered, so publishing one allowed record beside a disallowed one buys
    nothing. ``cap`` truncates AFTER every answer has been judged: truncating
    first would leave the tail unread, so a hostile resolver could hide a private
    answer past the cap.

    ``resolver`` is injectable (a ``getaddrinfo``-shaped callable) so the policy
    is testable without DNS. Stdlib-only, so this module keeps its no-cycle
    guarantee.
    """
    resolve = resolver or socket.getaddrinfo
    try:
        infos = resolve(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise AddressRefusal(
            AddressRefusal.UNRESOLVED, host, detail=e.__class__.__name__) from e
    addresses: list[str] = []
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except (IndexError, TypeError, ValueError) as e:
            raise AddressRefusal(
                AddressRefusal.UNREADABLE, host,
                detail=e.__class__.__name__) from e
        if not is_global_address(addr):
            raise AddressRefusal(
                AddressRefusal.NON_GLOBAL, host, address=str(addr))
        text = str(addr)
        if text not in addresses:
            addresses.append(text)
    if not addresses:
        raise AddressRefusal(AddressRefusal.EMPTY, host)
    return tuple(addresses[:cap] if cap is not None else addresses)


def resolve_webhook_addresses(host: str, port: int, *, resolver=None) -> tuple[str, ...]:
    """Resolve ``host`` for a delivery and return its addresses **only if every
    one passes** :func:`is_global_address` (#8103, the connect-time half).

    The registration predicate never resolves, so the answer DNS gives at
    DISPATCH is the first thing that sees the real destination. This is where
    that answer is judged: a name whose A/AAAA record is loopback, private,
    link-local (the cloud metadata endpoint included), multicast or otherwise
    non-global is refused — as is a MIXED answer (public v4 beside private v6),
    which is refused WHOLE rather than filtered, so publishing one allowed
    record beside a disallowed one buys nothing.

    The loop itself lives in :func:`resolve_global_addresses` (shared with
    ``cimd``); this wrapper owns only the receipt-readable wording a tenant sees
    on a failed delivery. ``resolver`` is injectable so the policy is testable
    without DNS. Raises ``ValueError``; never ``AddressRefusal``, which is an
    internal carrier.
    """
    try:
        return resolve_global_addresses(host, port, resolver=resolver)
    except AddressRefusal as e:
        if e.reason == AddressRefusal.UNRESOLVED:
            raise ValueError(
                f"webhook target {host!r} could not be resolved at connect time "
                f"({e.detail}) — refusing to deliver") from e
        if e.reason == AddressRefusal.UNREADABLE:
            raise ValueError(
                f"webhook target {host!r} resolved to an unreadable address "
                f"({e.detail}) — refusing to deliver") from e
        if e.reason == AddressRefusal.NON_GLOBAL:
            raise ValueError(
                f"webhook target {host!r} resolves to a non-global address "
                f"({e.address}) — loopback/private/link-local targets are refused "
                f"at connect time") from e
        raise ValueError(
            f"webhook target {host!r} did not resolve at connect time — "
            f"refusing to deliver") from e


def validate_public_url(url: str, *, label: str = "webhook url") -> str:
    """Validate an OUTBOUND, caller-supplied public URL (SSRF guard). Returns it.

    ⛔ ONE POLICY, TWO CALLERS (#15761 Slice 2). This body was
    ``validate_webhook_url``'s and nothing in it is webhook-shaped: the
    questions it asks — is the scheme fetchable, does the URL carry
    credentials, is the host a blocked name, is the address globally
    routable — are the questions EVERY server-side fetch of a
    caller-supplied URL must ask. So the document-ingestion ``url=`` arm
    (``tortoise/document_ingest.py``, #15761) calls THIS function rather
    than growing a second copy: two copies of an SSRF predicate drift
    exactly as two copies of anything do, and the one that drifts is the
    one nobody re-reads. ``label`` lets each caller keep its own noun in
    the sentence ("webhook url" / "url") while the RULE stays here —
    the same split :func:`resolve_global_addresses` makes between the
    algorithm and the caller-owned wording.

    A tenant-supplied webhook URL is a server-side request to an address the
    tenant chose — i.e. exactly SSRF. This is the registration-time gate: it
    rejects the scheme/credential/host shapes that can never be a legitimate
    public callback, so a new subscription cannot be pointed at the process's
    own loopback, a private RFC 1918 / ULA address, a link-local address, or
    the cloud instance-metadata endpoint.

    Rules (each raises ``ValueError`` with a caller-readable message):

    * scheme must be ``http`` or ``https`` — no ``file:``/``gopher:``/
      ``unix:`` or any other scheme ``httpx`` might be taught to handle;
    * no userinfo (``https://user:pass@host/``) — the credentials would be
      stored in the graph and logged in receipts, and they add nothing;
    * a host is required, and it must not be a blocked name, a blocked
      suffix, or an IP LITERAL that :func:`is_global_address` rejects (loopback,
      private, link-local, multicast, reserved, unspecified, IPv6 ULA, NAT64 and
      the deprecated 6to4-relay / site-local ranges) — see that function for the
      exact ranges rather than for a list that can re-stale here;
    * the URL must be at most ``MAX_WEBHOOK_URL_LEN`` characters.

    DNS REBINDING is NOT closed HERE, and no longer left open: this is the
    registration-time HALF. A public name that resolves to a private address is
    accepted here (nothing resolves the name at registration) and can be
    re-pointed between registration and dispatch, so the delivery transport
    resolves at CONNECT time, judges every answer with the SAME predicate
    (:func:`is_global_address`, via :func:`resolve_webhook_addresses`) and dials
    the vetted ADDRESS rather than handing the name back to the resolver —
    see ``webhook_delivery._pinned_targets`` (#8103). A refusal there is a
    delivery receipt, not a silent success.

    Why this is not a second loopback predicate (#1647 P1-3, the
    ``config.LOOPBACK_HOSTS`` single-source rule): it is a DIFFERENT question.
    That predicate answers "does this URI point at the local test box" for the
    docker/embedded redirect, over three host names; this one answers "is this
    an address the process may be made to call", over every non-global range
    plus the name forms that resolve to one. It also CANNOT reuse that
    constant: this module is stdlib-only by design (its docstring) and
    ``config`` imports from ``tortoise``. The containment invariant is pinned
    by ``tests/test_webhook_delivery.py`` instead — every host the shared
    predicate refuses is refused here.
    """
    if not isinstance(url, str) or not url:
        raise ValueError(f"{label} must be a non-empty string")
    if len(url) > MAX_WEBHOOK_URL_LEN:
        raise ValueError(
            f"{label} exceeds the {MAX_WEBHOOK_URL_LEN}-character cap")

    try:
        parts = urlsplit(url)
    except ValueError as e:  # malformed IPv6 literal / bad port
        raise ValueError(f"{label} is not parseable: {e}") from e
    if parts.scheme not in ("http", "https"):
        raise ValueError(
            f"{label} scheme must be http or https, not "
            f"{parts.scheme or '(none)'}")
    # Read userinfo through the ONE decoding rule (#3039) rather than by hand off
    # the urlsplit result: a raw `.username`/`.password` read is exactly the shape
    # `test_from_uri_userinfo` guards. Local import keeps this module cycle-free.
    from tortoise.config import parse_uri_userinfo

    if any(parse_uri_userinfo(url)):
        raise ValueError(f"{label} must not carry credentials (user:pass@)")
    try:
        # `.rstrip(".")`: a trailing dot is an FQDN spelling of the SAME name
        # (``localhost.`` resolves to loopback exactly as ``localhost`` does), so
        # it must be normalised BEFORE the name blocklist — otherwise every
        # check below is comparing against a string the resolver never sees.
        host = (parts.hostname or "").strip().lower().rstrip(".")
        port = parts.port
    except ValueError as e:  # non-numeric / out-of-range port
        raise ValueError(f"{label} has an invalid port: {e}") from e
    if not host:
        raise ValueError(f"{label} has no host")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{label} port {port} is outside 1-65535")
    if host in _BLOCKED_WEBHOOK_HOSTS or host.endswith(_BLOCKED_WEBHOOK_HOST_SUFFIXES):
        raise ValueError(
            f"{label} host {host!r} is a local/private name — the "
            f"target must be a public address")
    # A bare single-label host (``http://db/``) is a container-network name on
    # every deployment we run on: it has no public DNS meaning. Public targets
    # are FQDNs (``hooks.example.com``) or public IP literals.
    if "." not in host and ":" not in host:
        raise ValueError(
            f"{label} host {host!r} is a single-label name — the "
            f"target must be a public host")
    literal = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        addr = ipaddress.ip_address(literal)
    except ValueError:
        # Not the canonical text form — but the C resolver ALSO accepts legacy
        # numeric spellings (`127.1`, `0x7f.1`, `2130706433`), and `ipaddress`
        # rejects every one of them. Asking by character class is what let
        # `0x7f.1` through a digits-only guard: a class covers the spellings you
        # thought of, and hex octets were not one of them. So ask the SAME
        # question the resolver asks — if `inet_aton` can read it, it IS an
        # address, whatever it looks like — and let the is_global check below
        # refuse it. A DNS name fails inet_aton and keeps the residual above.
        try:
            addr = ipaddress.ip_address(
                socket.inet_ntoa(socket.inet_aton(literal)))
        except (OSError, ValueError):
            addr = None  # a DNS name: accepted HERE, judged at connect time (#8103)
    if addr is not None and not is_global_address(addr):
        raise ValueError(
            f"{label} host {host!r} is not a globally routable address "
            f"(loopback/private/link-local/reserved targets are refused)")
    return url


def validate_webhook_url(url: str) -> str:
    """Validate an OUTBOUND webhook target (SSRF guard). Returns the URL.

    The webhook door's own noun for :func:`validate_public_url`, which owns
    the rule. Kept as a NAME because it is the published surface both halves
    of the webhook SSRF control call (registration here, connect-time in
    ``webhook_delivery._pinned_targets``), and because its callers should not
    have to know that a document fetch now shares the predicate.
    """
    return validate_public_url(url, label="webhook url")


# ── Publication redaction (public issue bodies / chat messages, #3293) ─────
#
# The THIRD redaction family, and the only one whose sink leaves the product:
# an ops incident is filed as a PUBLIC GitHub issue (label ``dr:backup``) plus a
# Telegram push, so a leak there is not recoverable by deleting a comment —
# the mirror of the capture table's "purpose-built for PERSISTENCE" rationale
# above. What the boundary accepts is ``any app-controlled string`` — an
# exception message is the shape that bites (a storage error echoing a signed
# URL, a config error quoting a credential) — so the sink must not trust the
# caller to have redacted first.
#
# Deliberately NOT a reuse of its neighbours:
#
#   * ``redact_error``/``_redact_message`` — formats an exception message for a
#     CALLER. Its replacements destroy text, its output is capped at 200 chars
#     (silent truncation for a detail dict), and its patterns target INTERNALS
#     (paths, URI userinfo) rather than credential SHAPES.
#   * ``redact_secrets`` — correct, and reused below, but shape-only by
#     construction: it carries no rule for a credential that rides a URL QUERY
#     PARAMETER, which is exactly the shape a storage error echoes (a signed
#     R2/S3 URL: ``?X-Amz-Signature=…``).
#
# The query-parameter rule mirrors the two publication scrubbers that already
# ship — the bash drivers ``.github/scripts/availability-watchdog.sh`` and
# ``availability-liveness.sh``. Both carry that rule, and both apply it AT THE
# PUBLICATION BOUNDARY, "the last point before publication, so a future caller
# cannot" publish unredacted text. ``_PUBLICATION_SHAPES`` below MIRRORS their
# query-parameter rule rather than re-inventing it.
#
# ⛔ DELIBERATELY NOT COPIED — from ``.github/scripts/registry-cron.sh`` (its
# ``redact()``), NOT from the availability drivers: that driver's
# ``(KEY|TOKEN|SECRET|…)[=:] value`` context rule and the loose
# ``[A-Za-z0-9+/_.=-]{20,}`` catch-all it ends with. A DR incident detail LEANS
# on ``backup_key`` (the RTO-breach incident names the artifact to restore, and
# a triager reads it from the issue body), so a key-NAME-anchored rule would
# redact the one field the incident exists to carry, and the bare catch-all
# would destroy every backup key in every DR body. Shape-only is the trade this
# boundary makes.
_PUBLICATION_SHAPES: tuple[tuple[re.Pattern[str], str], ...] = (
    # A credential in a QUERY PARAMETER — the signed-URL / presigned-request
    # shape (``X-Amz-*`` is the S3/R2 signing family) plus the generic
    # ``?token=``/``&key=`` spellings. Anchored on a parameter NAME, so it is a
    # shape match, not a substring heuristic: prose containing "key" is safe.
    #
    # ⛔ The ``(?!<redacted>)`` lookahead is LOAD-BEARING, not decoration: the
    # body class excludes ``<`` (so the rule cannot swallow an XML/HTML tag), so
    # without it a SECOND pass matches the EMPTY string after ``=`` and appends a
    # second marker (``=<redacted><redacted>``) — the function's idempotence was
    # false and this is what makes it true (pinned by
    # ``TestRedactForPublication::test_is_idempotent``).
    (re.compile(
        r"([?&](?:token|key|secret|sig|signature|api_key|apikey|access_token"
        r"|credential|password|passwd|x-amz-signature|x-amz-credential"
        r"|x-amz-security-token)=)(?!<redacted>)[^&\s\"'<>]*",
        re.IGNORECASE),
     r"\1<redacted>"),
    # A Telegram bot-token shape (``<digits>:<base64-ish>``) — the credential of
    # the very channel an incident is pushed to. Mirrors the bash drivers'
    # ``[0-9]{6,12}:[A-Za-z0-9_-]{30,}`` so the two boundaries agree.
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}"), "<redacted>"),
    # The R2 endpoint HOST — the Cloudflare account id riding a URL HOST rather
    # than a query parameter (#15352). This repo DERIVES that host from
    # ``R2_ACCOUNT_ID`` (``hosted_backup._r2_endpoint_from_env``:
    # ``https://<account>.r2.cloudflarestorage.com``) and hands it to botocore as
    # ``endpoint_url``, whose own messages embed it verbatim (``Could not connect
    # to the endpoint URL: "…"``) and whose wrappers re-raise it into
    # ``status.storage_error`` — a field
    # ``.github/scripts/registry-cron.sh`` publishes into a PUBLIC issue body.
    #
    # ⛔ Neither the path tier NOR ``redact_error`` is a control for this. Measured,
    # and stated so it reproduces: the path tier does not fire on the host AT ALL —
    # it either leaves the URL untouched (account id intact) or, when the path
    # carries a ``/data/``/``/tmp/``/``/tortoise/`` segment, consumes the whole URL
    # from the scheme's ``//`` onward, host included (``https:/***``). It is never a
    # rule that removes the account id and keeps the URL usable.
    #
    #   https://<acct>.r2.cloudflarestorage.com                       -> untouched
    #   https://<acct>.r2.cloudflarestorage.com/backups/…/dump.enc    -> untouched
    #   https://<acct>.r2.cloudflarestorage.com/backups/…/data/…      -> https:/***
    #
    # ``redact_error`` is incidental in the same two directions, so it is not a
    # control either. The bash driver's ``redact()`` DOES remove the account id, but
    # only incidentally via its generic ``[A-Za-z0-9+/_.=-]{20,}`` rule — the very
    # kind of incidental catch this boundary exists to replace. A HOST SHAPE is
    # deterministic, and being a shape (not a path) it still applies when
    # ``redact_paths=False``. The optional jurisdiction label is real in CF's
    # scheme (``<account>.eu.r2.cloudflarestorage.com``).
    (re.compile(
        r"\b[0-9a-f]{32}(?:\.(?:eu|fedramp))?\.r2\.cloudflarestorage\.com\b",
        re.IGNORECASE),
     "<redacted-r2-endpoint>"),
)


def redact_for_publication(text: str, *, redact_paths: bool = True) -> str:
    """Scrub app-controlled text before it reaches a PUBLIC sink (#3293).

    Applied at the publication boundary (``alert_store``'s issue body / title /
    Telegram text) so no CALLER has to remember it — the same "last point
    before publication" placement the bash DR drivers use. Composed of the two
    controls that already exist plus the shapes the public boundary adds:

      1. :func:`redact_secrets` — the anchored vendor table. First, so the
         highest-precision control sees the original bytes and a matched span is
         replaced WHOLE (mutating text first could split a token into a fragment
         that no longer matches).
      2. ``_REDACT_PATTERNS`` — internals out of a message: credential-bearing
         URI userinfo (``scheme://user:pass@host``) and filesystem paths. The
         path rules are SKIPPED when ``redact_paths=False`` — a DR incident
         ``detail`` carries ``backup_key``, which is itself a path
         (``backups/<team>/data/…/dump.enc``) and must survive to triage, so
         ``alert_store._body`` passes ``redact_paths=False``. Credential SHAPES
         (vendor tokens, URI userinfo, query params) are scrubbed either way.
      3. ``_PUBLICATION_SHAPES`` — credential-bearing query parameters, the
         Telegram bot-token shape, and the R2 endpoint host that carries the
         Cloudflare account id (see the notes above for what is NOT included).

    Returns ``str`` always. Unlike ``redact_secrets`` no counts are returned:
    this is a last-line-of-defense scrub over text that is about to leave the
    process, not a receipt the caller records.

    Idempotent — every rule's anchor is unsatisfiable inside an already-emitted
    ``[REDACTED:<kind>]``/``<redacted>`` marker — so re-scrubbing a body (a
    retried push, a re-render) cannot compound. Text carrying no matching shape
    is returned byte-identical.
    """
    if not isinstance(text, str):
        # Same contract as ``redact_secrets``: never ``str()``-and-return
        # unscanned, because a container's repr can itself carry a credential.
        text = "" if text is None else str(text)
    if not text:
        return text
    out, _counts = redact_secrets(text)
    for pattern, repl in (_REDACT_PATTERNS if redact_paths
                          else _REDACT_CREDENTIAL_PATTERNS):
        out = pattern.sub(repl, out)
    for pattern, repl in _PUBLICATION_SHAPES:
        out = pattern.sub(repl, out)
    return out


# ── Env helpers ────────────────────────────────────────────────────────────

def env_int(name: str, default: int) -> int:
    """Read an integer env var with a default; invalid values fall back."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default
