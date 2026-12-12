"""Shared analytic-feed engine: staging, fenced cursor, reading projection, erasure.

The ONE base every direct-SaaS analytic feed is built on (``#15899`` PostHog,
``#15910`` Stripe + hosted-signup). Design of record:
``docs/architecture/INTEGRATION-ARCHITECTURE.md`` rev 7 — §2.2 (the Postgres
staging bridge is strictly upstream of ``live_write`` and is NEVER a
``rebuild_all`` authority), §3.1–§3.3 (single-value structural readings), §4
(non-resurrecting erasure), §5/§6 (per-provider adapters).

What lives here, and why it is shared:

* :class:`AnalyticFeedStore` — PII-minimized snapshot persistence in
  ``connector_snapshot_runs`` / ``connector_snapshot_rows``, with EVERY run and
  cursor advance fenced on ``connectors.config_generation`` so a worker that
  started under an older config cannot write under a newer one.
* :func:`project_indicator_reading` — the idempotent projection of one
  single-value ``:Event`` reading (``money`` / ``percent`` / ``quantity``) with
  ``:Source`` provenance. ⛔ It never mints a numeric ``:Point``: an indicator
  reading is an Event about an indicator Object, which is what keeps the graph
  from bloating with one numeric node per measurement.
* :class:`AnalyticFeedConnector` — the bound-instance contract the provider
  adapters subclass. The method set is deliberately small and provider-agnostic;
  a subclass supplies the HTTP/auth/mapping half and nothing else.
* :func:`erase_customer_pii` — the five-surface, non-resurrecting erasure.
* :func:`mount_analytic_routers` — provider REST routers are mounted ONCE, from
  ``hosted_api``, so each provider PR adds its routes with zero edits to that
  file.

⛔ Two invariants to keep when extending this module:

1. **Staging is never authoritative.** Truncating ``connector_snapshot_*`` must
   lose nothing ``rebuild_all`` needs — the authoritative copy of every reading
   is the record/journal, and the staging tables exist only so a re-fetch can be
   compared and a cursor resumed.
2. **An erasure is durable.** A tombstone in ``connector_erasure_tombstones``
   is what a later poll, a stale-cursor replay and a full-state reconcile all
   consult, because none of them can rely on the staging rows (which are gone
   by then) or on the graph (which the provider will happily re-deliver).
"""
from __future__ import annotations

import importlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tortoise import supabase_control as sc
from tortoise.live import TERMINAL_EXCLUDED_STATUSES
from tortoise.money import PAYLOAD_MAX_DEPTH
from tortoise.quantity import QUANTITY_EXPONENT, QUANTITY_MINOR
from tortoise.source_credibility import SOURCE_KIND_DEFAULTS as _SOURCE_KINDS

__all__ = [
    "AnalyticFeedConnector",
    "AnalyticFeedStore",
    "AnalyticReading",
    "AnalyticSnapshotRow",
    "ErasureReport",
    "PiiInSnapshotError",
    "ReadingSpec",
    "SnapshotKey",
    "SnapshotRowRecord",
    "SnapshotRunSpec",
    "StaleConfigGenerationError",
    "erase_customer_pii",
    "list_snapshot_runs",
    "mount_analytic_routers",
    "project_indicator_reading",
    "register_analytic_provider",
]

_logger = logging.getLogger(__name__)

#: The marker written where an erased value used to be. Deliberately not the
#: empty string: an operator reading a cursor must be able to tell "this was
#: scrubbed" from "this was never set".
ERASED_MARKER = "[ERASED]"

#: Keys a normalized snapshot payload may NEVER carry. The staging tables are
#: PII-minimized by design (§4): a raw card number, a billing address, a phone
#: number, an email address, a webhook body or an invoice PDF is the exact
#: material an erasure request is about, so it must never be persisted to be
#: erased later.
#:
#: ⛔ ``email``/``customer_email`` are here because the migration's own comment
#: (``20261212000002_…:125``) tells a reader that ``external_coordinate`` is
#: never a person's email/phone. That claim is only true if the deny-list
#: actually names email: it used to omit it, so ``{"email": "a@b.c"}`` was
#: staged into a table every org member can ``SELECT`` under RLS while the guard
#: read as covering it.
#:
#: ⛔ AND A DENY-LIST OF KEYS CANNOT COVER THE COORDINATE, WHICH IS A VALUE: it
#: never sees one. The coordinate's SHAPE is therefore graded separately, at the
#: same seam, by :func:`_refuse_person_coordinate` — a comment is not a control.
FORBIDDEN_PII_KEYS: frozenset[str] = frozenset({
    "card", "card_number", "billing_address", "phone", "email",
    "customer_email", "raw_webhook", "invoice_pdf",
})

#: Shapes that make a staging coordinate a PERSON rather than a provider id.
#: An email is unambiguous. A phone number is accepted only in a WRITTEN form (a
#: leading ``+`` or a separator) or as a bare run of 10+ digits — a shape rule,
#: not a validator, because a coordinate's VALUE carries no region or provenance
#: to validate against. Two consequences are deliberate and must not be
#: mis-stated again (both were wrong here once, and the wrongness was invisible
#: while the tests only pinned ``20261212``):
#:
#: A DATE IS ALWAYS ACCEPTED, in both spellings the feeds use — bare
#: (``20261212``) and ISO (``2026-12-12``, ``2026-12-12T00:00:00Z``). Without the
#: explicit exemption the hyphenated spelling matched the phone shape and its
#: ``-`` counted as the "written form" separator, so the same date was refused
#: as a phone number purely because of how it was punctuated.
#:
#: A BARE 10-DIGIT RUN IS REFUSED, deliberately — and that includes an
#: epoch-seconds coordinate like ``1755000000``. That shape is ambiguous with no
#: way out: a bare area-code-first phone number is also ten digits, and no shape
#: rule can separate them (libphonenumber's own FAQ is that the parser cannot
#: even tell whether a number's leading digits are a country code or the start
#: of the national number, which is why it requires a region). This control
#: therefore fails CLOSED on the ambiguous shape: a refused epoch is loud
#: friction the provider routes around (write the window in ISO, or key the row
#: on its own opaque id), while an accepted bare phone silently lands a person's
#: number in a table every org member can ``SELECT`` under RLS.
_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DATE_SHAPE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?Z?)?$")
_PHONE_SHAPE = re.compile(r"^\+?[(\d][\d\s().\-]{5,}$")


class StaleConfigGenerationError(RuntimeError):
    """A worker acting on an old ``connectors.config_generation`` was refused.

    Raised BEFORE any write: the run is not persisted, the cursor does not
    advance, and the provider's ``sync_status`` is not clobbered. The worker's
    next pass re-reads the config and starts again under the current generation.
    """


class PiiInSnapshotError(ValueError):
    """A snapshot row carried a forbidden raw-PII key and was refused."""


# ── value objects ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SnapshotRunSpec:
    """Everything one committed snapshot run must record (§2.2)."""

    org_id: str
    graph_id: str
    connector_id: str
    config_generation: int
    provider: str
    period_start: str
    period_end: str
    payload_hash: str
    observed_at: str | None = None
    definition_version: str = "v1"
    watermark_cursor_snapshot: dict | None = None


@dataclass(frozen=True)
class SnapshotRowRecord:
    """One PII-minimized staging row."""

    entity_kind: str
    external_coordinate: str
    effective_at: str
    normalized_payload: Mapping[str, Any] = field(default_factory=dict)
    expires_at: str | None = None


@dataclass(frozen=True)
class AnalyticSnapshotRow:
    """Provider-facing spelling of a staging row (convertible to a record).

    Kept as its own name because a provider adapter builds it from provider
    objects, and the store's own input type should not leak provider naming.
    """

    entity_kind: str
    external_coordinate: str
    effective_at: str
    normalized_payload: Mapping[str, Any] = field(default_factory=dict)
    expires_at: str | None = None

    def as_record(self) -> SnapshotRowRecord:
        return SnapshotRowRecord(
            entity_kind=self.entity_kind,
            external_coordinate=self.external_coordinate,
            effective_at=self.effective_at,
            normalized_payload=self.normalized_payload,
            expires_at=self.expires_at,
        )


@dataclass(frozen=True)
class ReadingSpec:
    """One single-value indicator reading to project (#15910/#15899).

    ``origin_key`` is the idempotency identity: the SAME key twice is the SAME
    reading, so a retry or a duplicate provider delivery emits nothing new.
    """

    indicator_slug: str
    indicator_name: str
    value_props: Mapping[str, Any]
    started_at: str
    period_start: str
    period_end: str
    definition_version: str
    source_url: str
    source_kind: str
    origin_key: str
    admission_scope: str = "org:default"
    #: See :attr:`AnalyticReading.external_coordinate` — the panel door needs the
    #: same reachable handle for the erasure sweep.
    external_coordinate: str | None = None


@dataclass(frozen=True)
class SnapshotKey:
    """The identity of ONE metric within ONE window at ONE config generation.

    ``coordinate()`` is what lands on the ``:Event`` as ``snapshotCoordinate``,
    so a provider can find the live reading for a window without a scan and
    without inventing its own idempotency scheme. ``config_generation`` is part
    of the identity on purpose: after a config rotation the same window is a NEW
    reading, not a correction of the old one (the definition may have changed).
    """

    connector_id: str
    metric_key: str
    window_start: str
    window_end: str
    config_generation: int

    def coordinate(self) -> str:
        return (
            f"{self.connector_id}:{self.metric_key}:"
            f"{self.window_start}:{self.window_end}:{self.config_generation}"
        )

    def event_id(self, revision: int = 1) -> str:
        return f"{self.coordinate()}:rev{revision}"


@dataclass(frozen=True)
class AnalyticReading:
    """One provider observation, ready to be projected as an ``:Event``."""

    snapshot_key: SnapshotKey
    indicator_slug: str
    indicator_name: str
    value_props: Mapping[str, Any]
    started_at: str
    window_start: str
    window_end: str
    observed_at: str
    definition_version: str
    source_kind: str
    source_uri: str
    payload_hash: str
    admission_scope: str = "org:default"
    #: The STAGED coordinate this reading was derived from (a snapshot row's
    #: ``external_coordinate``), when the provider knows it. It is what makes the
    #: reading reachable by :func:`erase_customer_pii`'s label-anchored sweep:
    #: the reading's own ``snapshot_coordinate`` is a metric-window identity, not
    #: the person/row key an erasure request names. Declared LAST so the
    #: positional/keyword construction existing callers use is unchanged.
    external_coordinate: str | None = None
    #: ``"money"`` / ``"percent"`` / ``"quantity"`` — REPORTED, never used to
    #: reinterpret ``value_props``: the props ARE the value, and a second decoder
    #: is how two shapes come to disagree about what they hold.
    value_kind: str = "quantity"
    numeric_value: float | None = None
    unit: str | None = None


@dataclass
class ErasureReport:
    """What one erasure actually did, surface by surface (§4)."""

    external_coordinate: str
    snapshot_rows_deleted: int = 0
    tombstone_recorded: bool = False
    runs_scrubbed: int = 0
    graph_entities_deleted: int = 0
    cursor_scrubbed: bool = False
    dead_letter_scrubbed: int = 0
    vector_purged: bool = False
    record_redacted: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "external_coordinate": self.external_coordinate,
            "snapshot_rows_deleted": self.snapshot_rows_deleted,
            "tombstone_recorded": self.tombstone_recorded,
            "runs_scrubbed": self.runs_scrubbed,
            "graph_entities_deleted": self.graph_entities_deleted,
            "cursor_scrubbed": self.cursor_scrubbed,
            "dead_letter_scrubbed": self.dead_letter_scrubbed,
            "vector_purged": self.vector_purged,
            "record_redacted": self.record_redacted,
        }


# ── provider registry (mounted ONCE, by hosted_api) ─────────────────────────

#: ``source_type`` → ``{"connector_cls": …, "router_factory": …}``.
#:
#: A provider module registers itself at IMPORT time, and
#: :func:`mount_analytic_routers` imports the optional modules listed below. That
#: is what lets PR 2 (Stripe/Funnel) and PR 3 (PostHog) each add REST routes
#: without touching ``hosted_api.py``.
_PROVIDERS: dict[str, dict[str, Any]] = {}

#: Modules tried, in order, when routers are mounted. A module that is not
#: shipped yet is INERT — see :func:`mount_analytic_routers` for the precise
#: (and deliberately narrow) condition under which its absence is tolerated.
_OPTIONAL_PROVIDER_MODULES: tuple[str, ...] = (
    "tortoise.connectors.posthog",
    "tortoise.connectors.stripe_connector",
    "tortoise.connectors.funnel_connector",
)

#: The ``app.state`` attribute the already-mounted prefixes live on, so a second
#: ``mount_analytic_routers`` call (a lifespan may legally run more than once in
#: a process — this repo's own suite does) cannot mount a route twice.
_MOUNTED_STATE_ATTR = "analytic_router_prefixes"


def register_analytic_provider(
    source_type: str, *,
    connector_cls: type | None = None,
    router_factory: Callable[[], Any] | None = None,
) -> None:
    """Register one analytic provider (called at a provider module's import)."""
    _PROVIDERS[source_type] = {
        "connector_cls": connector_cls,
        "router_factory": router_factory,
    }


def mount_analytic_routers(app: Any) -> list[str]:
    """Import the optional providers and mount their routers once.

    ⛔ THE ABSENCE TOLERANCE IS NARROW ON PURPOSE: a ``ModuleNotFoundError`` is
    swallowed ONLY when ``exc.name`` is the provider module ITSELF, i.e. when
    that provider has not shipped yet. Anything else — a missing third-party
    dependency, a typo'd symbol, a broken import inside a module that DOES
    exist — propagates. A blanket ``except ImportError`` here would turn every
    broken provider into a silently route-less connector at boot, which is the
    fail-open shape ``#15448``'s doctrine exists to prevent.

    Idempotent: the mounted prefixes are tracked on ``app.state``, so calling
    this twice mounts nothing twice and returns the same list.
    """
    for module_name in _OPTIONAL_PROVIDER_MODULES:
        try:
            importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise
            _logger.debug(
                "analytic provider %s not shipped yet — inert", module_name)

    mounted: set[str] = set(getattr(app.state, _MOUNTED_STATE_ATTR, None) or ())
    for source_type, provider in _PROVIDERS.items():
        router_factory = provider.get("router_factory")
        if router_factory is None:
            continue
        prefix = f"/v1/connectors/{source_type}"
        if prefix in mounted:
            continue
        router = router_factory()
        if router is None:
            continue
        app.include_router(router, prefix=prefix)
        mounted.add(prefix)
        _logger.info("mounted analytic-feed router at %s", prefix)
    setattr(app.state, _MOUNTED_STATE_ATTR, mounted)
    return sorted(mounted)


def list_snapshot_runs(cp: Any, *, org_id: str, connector_id: str,
                       limit: int = 20) -> list[dict]:
    """Recent snapshot runs for one connector (staging is a read surface)."""
    return sc.snapshot_runs_list(cp, org_id=org_id, connector_id=connector_id,
                                 limit=limit)


# ── the store: staging + fenced cursor ──────────────────────────────────────

def _as_row_record(row: SnapshotRowRecord | AnalyticSnapshotRow) -> SnapshotRowRecord:
    if isinstance(row, AnalyticSnapshotRow):
        return row.as_record()
    if isinstance(row, SnapshotRowRecord):
        return row
    raise TypeError(
        "a snapshot row must be SnapshotRowRecord or AnalyticSnapshotRow, got "
        f"{type(row).__name__}")


def _refuse_person_coordinate(coordinate: str) -> None:
    """Refuse a staging coordinate whose VALUE is a person's email or phone.

    ⛔ The deny-list inspects mapping KEYS and can never see a value, so the
    coordinate — which IS the row's identity value — is graded by shape here.
    Without this the migration's "never a person's email/phone" comment was a
    guarantee nothing enforced: ``external_coordinate="jane@example.com"``
    staged into a table every org member can ``SELECT`` under RLS, and PR 2's
    signup feeds are naturally keyed by exactly that.
    """
    text = str(coordinate).strip()
    if _EMAIL_SHAPE.match(text):
        raise PiiInSnapshotError(
            f"snapshot row coordinate {coordinate!r} is an EMAIL ADDRESS, not "
            "a provider id — the staging tables are PII-minimized by design "
            "(INTEGRATION-ARCHITECTURE §4); key the row on the provider's own "
            "opaque id (or a hash of the address) instead")
    if _DATE_SHAPE.match(text):
        # A date is not a phone number in either spelling — see _DATE_SHAPE's
        # note above the constants. Checked BEFORE the phone arm, which would
        # otherwise read the ISO form's hyphens as a phone's separators.
        return
    if _PHONE_SHAPE.match(text):
        digits = sum(1 for char in text if char.isdigit())
        written = text.startswith("+") or any(
            char in text for char in " -()")
        if digits >= 7 and (written or digits >= 10):
            raise PiiInSnapshotError(
                f"snapshot row coordinate {coordinate!r} is a PHONE NUMBER, "
                "not a provider id — the staging tables are PII-minimized by "
                "design (INTEGRATION-ARCHITECTURE §4); key the row on the "
                "provider's own opaque id (or a hash of the number) instead")


def _refuse_forbidden_pii(payload: Any, *, coordinate: str) -> None:
    """Refuse raw PII, at any depth — in the payload's KEYS and the coordinate."""
    _refuse_person_coordinate(coordinate)
    seen: set[int] = set()
    stack: list[tuple[object, int]] = [(payload, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > PAYLOAD_MAX_DEPTH:
            raise PiiInSnapshotError(
                f"snapshot row {coordinate!r} nests deeper than "
                f"{PAYLOAD_MAX_DEPTH} levels — refused rather than stored "
                "unchecked")
        if isinstance(node, (Mapping, list, tuple)):
            if id(node) in seen:
                continue
            seen.add(id(node))
        if isinstance(node, Mapping):
            offending = FORBIDDEN_PII_KEYS & {str(k) for k in node}
            if offending:
                raise PiiInSnapshotError(
                    f"snapshot row {coordinate!r} carries forbidden raw-PII "
                    f"key(s) {sorted(offending)} — the staging tables are "
                    "PII-minimized by design (INTEGRATION-ARCHITECTURE §4); "
                    "store the derived field, never the raw material")
            stack.extend((v, depth + 1) for v in node.values()
                         if isinstance(v, (Mapping, list, tuple)))
        elif isinstance(node, (list, tuple)):
            stack.extend((item, depth + 1) for item in node
                         if isinstance(item, (Mapping, list, tuple)))


def _coordinate_prop(external_coordinate: str | None) -> dict[str, str]:
    """The ``externalCoordinate`` prop a reading carries, when it names one.

    ⛔ THIS IS WHAT MAKES THE ERASURE SWEEP LIVE. ``_ERASURE_COORDINATE_SWEEP``
    matches this property, and until the record paths stamped it here the sweep
    matched ZERO nodes this foundation created: a reading's own props carry
    ``snapshotCoordinate`` (a metric-window identity), so the graph surface of
    ``erase_customer_pii`` erased only the fixtures that hand-set the prop and
    reported success over a reading that survived — which ``rebuild_all`` then
    faithfully re-created.
    """
    if not external_coordinate:
        return {}
    return {"externalCoordinate": str(external_coordinate)}


class AnalyticFeedStore:
    """Staging persistence + fenced cursor for one control plane."""
    def __init__(self, cp: Any) -> None:
        self.cp = cp

    # -- fences ---------------------------------------------------------

    def _current_generation(self, spec: SnapshotRunSpec) -> int | None:
        row = sc.connector_by_id(self.cp, spec.org_id, spec.connector_id)
        if row is None:
            return None
        generation = row.get("config_generation")
        return int(generation) if generation is not None else None

    def _refuse_stale(self, *, org_id: str, connector_id: str,
                      expected: int | None, actual: int | None) -> None:
        if actual is None:
            # A connector with NO generation is not verifiable, and an
            # unverifiable fence is not a fence: refuse rather than wave the
            # write through (the migration backfills every existing row, so this
            # is a broken deployment, not a normal state).
            raise StaleConfigGenerationError(
                f"connector {connector_id!r} in org {org_id!r} carries no "
                "config_generation, so a stale worker cannot be distinguished "
                "from a current one — refusing the write (run migration "
                "20261212000002)")
        if expected is not None and int(expected) != int(actual):
            raise StaleConfigGenerationError(
                f"connector {connector_id!r} in org {org_id!r} is at "
                f"config_generation {actual}, but this worker started at "
                f"{expected} — refusing the write so a stale pass cannot "
                "advance the cursor over a newer configuration")

    # -- runs -----------------------------------------------------------

    def begin_run(self, spec: SnapshotRunSpec) -> str:
        """Verify the fence, then record a ``running`` snapshot run."""
        actual = self._current_generation(spec)
        self._refuse_stale(org_id=spec.org_id, connector_id=spec.connector_id,
                           expected=spec.config_generation, actual=actual)
        row = sc.snapshot_run_create(
            self.cp,
            org_id=spec.org_id,
            graph_id=spec.graph_id,
            connector_id=spec.connector_id,
            config_generation=spec.config_generation,
            provider=spec.provider,
            period_start=spec.period_start,
            period_end=spec.period_end,
            payload_hash=spec.payload_hash,
            observed_at=spec.observed_at,
            definition_version=spec.definition_version,
            watermark_cursor_snapshot=spec.watermark_cursor_snapshot,
        )
        if not row or not row.get("run_id"):
            raise RuntimeError(
                f"failed to record a snapshot run for connector "
                f"{spec.connector_id!r} — nothing was staged")
        return str(row["run_id"])

    def write_rows(self, run_id: str, org_id: str, connector_id: str,
                   provider: str,
                   rows: Iterable[SnapshotRowRecord | AnalyticSnapshotRow]) -> int:
        """Stage PII-minimized rows, skipping any tombstoned coordinate.

        ⛔ The tombstone check is what makes an erasure survive a stale-cursor
        replay: the provider WILL re-deliver an erased customer on the next
        full reconcile, and the staging layer is the first place that delivery
        can be dropped.
        """
        tombstones = {
            row["external_coordinate"]
            for row in sc.erasure_tombstones_for_connector(
                self.cp, org_id=org_id, connector_id=connector_id)
            if row.get("external_coordinate")
        }
        written = 0
        for raw in rows:
            row = _as_row_record(raw)
            if row.external_coordinate in tombstones:
                # Erased on purpose: silently skipped, by design. Not an error —
                # the provider cannot know the customer asked to be forgotten.
                continue
            _refuse_forbidden_pii(row.normalized_payload,
                                 coordinate=row.external_coordinate)
            sc.snapshot_row_insert(
                self.cp,
                run_id=run_id,
                org_id=org_id,
                connector_id=connector_id,
                provider=provider,
                entity_kind=row.entity_kind,
                external_coordinate=row.external_coordinate,
                effective_at=row.effective_at,
                normalized_payload_jsonb=dict(row.normalized_payload),
                expires_at=row.expires_at,
            )
            written += 1
        return written

    def commit_run(self, run_id: str, *, org_id: str, connector_id: str,
                   expected_config_generation: int | None,
                   new_cursor: Mapping[str, Any] | None) -> None:
        """Advance the cursor (fenced) and mark the run ``committed``.

        ⛔ THE CURSOR WRITE COMES FIRST AND IT IS THE FENCE. If the generation
        moved while this pass ran, ``connector_update`` matches no row and this
        raises — so the run is never marked committed over a cursor that was not
        advanced, and a newer pass's cursor is never overwritten.

        ⛔ AN ABSENT GENERATION IS REFUSED, NOT SKIPPED. ``connector_update``
        omits its ``config_generation = $expected`` predicate when the value is
        ``None``, and a PostgREST PATCH with no predicate matches every row — so
        passing ``None`` would advance the cursor and stamp
        ``sync_status='completed'`` UNFENCED, the exact fail-open
        :meth:`_refuse_stale` exists to prevent ("an unverifiable fence is not a
        fence").
        """
        if expected_config_generation is None:
            raise StaleConfigGenerationError(
                f"refusing to advance the cursor of connector {connector_id!r} "
                f"in org {org_id!r} — no config_generation was supplied, and an "
                "absent fence is not a fence (it would PATCH every row)")
        kwargs: dict[str, Any] = {"sync_status": "completed"}
        if new_cursor is not None:
            kwargs["sync_cursor"] = dict(new_cursor)
        advanced = sc.connector_update(
            self.cp, org_id, connector_id,
            expected_config_generation=expected_config_generation,
            **kwargs)
        if not advanced:
            raise StaleConfigGenerationError(
                f"connector {connector_id!r} in org {org_id!r} moved to a "
                "newer config_generation while this pass ran — the cursor was "
                "NOT advanced and the run is NOT committed")
        sc.snapshot_run_update(cp=self.cp, run_id=run_id, org_id=org_id,
                              status="committed")

    def fail_run(self, run_id: str, *, org_id: str, connector_id: str,
                 error_msg: str,
                 expected_config_generation: int | None = None) -> None:
        """Mark the run ``failed`` — NEVER advancing the cursor.

        The provider status is only touched when the generation fence matches,
        so a stale worker that just tripped :class:`StaleConfigGenerationError`
        cannot write ``sync_status=error`` over a newer generation's healthy
        state.
        """
        sc.snapshot_run_update(cp=self.cp, run_id=run_id, org_id=org_id,
                              status="failed")
        if expected_config_generation is None:
            return
        sc.connector_update(
            self.cp, org_id, connector_id,
            sync_status="error", last_error=error_msg,
            expected_config_generation=expected_config_generation)


# ── reading projection ──────────────────────────────────────────────────────

def _terminal_params() -> dict[str, Any]:
    return {"terminal": sorted(TERMINAL_EXCLUDED_STATUSES)}


def _find_live_event_id(sdk: Any, prop: str, value: str) -> str | None:
    """The newest LIVE ``:Event`` carrying ``prop == value``, or ``None``."""
    rows = sdk._get_proj().g.ro_query(
        f"MATCH (e:Event) WHERE e.{prop} = $value "
        "AND (e.status IS NULL OR NOT (e.status IN $terminal)) "
        "RETURN e.id ORDER BY id(e) DESC LIMIT 1",
        params={"value": value, **_terminal_params()},
    ).result_set
    return str(rows[0][0]) if rows and rows[0] and rows[0][0] else None


#: ⛔ LABEL-ANCHORED, one branch per canonical label, in ONE round trip. The
#: unlabelled ``MATCH (n) WHERE n.externalCoordinate = $coord`` this replaces is
#: the shape ``docs/plans/2026-08-07-327-db-indexes.md §46`` names as the core
#: bug pattern: an unlabelled match bypasses the label index and cannot say
#: which labels it intends to cover. Completeness is safe for every node a
#: product writer can mint, because the writers of ``externalCoordinate`` in
#: this tree are (a) this module's own record paths — the reading ``:Event``
#: stamped by ``_create_reading_event``/``project_indicator_reading`` when the
#: reading names the staged coordinate (``external_coordinate``) — and (b) a
#: caller that passes ``graph_entity_ids`` explicitly. ⛔ THAT SENTENCE IS A
#: CLAIM ABOUT CODE, so it is pinned by a test that projects a reading through
#: the product path and erases it (``test_erasure_reaches_a_reading_the_product_
#: path_projected``): before that stamp existed this sweep matched ZERO nodes
#: this foundation created, reported ``graph_entities_deleted == 0``, and only
#: the hand-stamped fixtures were ever erased.
#:
#: ⛔ THE LABEL LIST HERE MUST EQUAL ``projection._CANONICAL_ENTITY_ID_PROPS``
#: and the query is a LITERAL because the Cypher census has to read it, so the
#: two are tied by a TEST rather than by construction:
#: ``test_erasure_sweep_covers_every_canonical_label`` reddens the moment a label
#: is added to the canonical set and not to this sweep — a test fails loudly
#: where a derived query would drift quietly, and this query stays greppable.
_ERASURE_COORDINATE_SWEEP = (
    "MATCH (n:Point) WHERE n.externalCoordinate = $coord RETURN n.id "
    "UNION ALL MATCH (n:Subject) WHERE n.externalCoordinate = $coord RETURN n.id "
    "UNION ALL MATCH (n:Object) WHERE n.externalCoordinate = $coord RETURN n.id "
    "UNION ALL MATCH (n:Source) WHERE n.externalCoordinate = $coord RETURN n.id "
    "UNION ALL MATCH (n:Event) WHERE n.externalCoordinate = $coord RETURN n.id"
)


def _require_registered_source_kind(source_kind: str) -> None:
    """Refuse an unregistered ``source_kind`` BEFORE the reading's Event is written.

    ⛔ THE ORDERING IS THE GUARANTEE. Registering a kind is what makes it a valid
    ``sourceKind``; graded after the journaled write instead, a refused
    projection left a durable ``:Event`` behind, and the caller's corrected retry
    then short-circuited on the idempotency lookup — returning ``created=False``
    for a reading that never got its ``:Source`` or ``references`` edge, while the
    door reported success. Both doors call this before ``_create_event``: the
    module-level ``project_indicator_reading`` (first thing, ahead of
    ``_ensure_indicator``) and the subclassed ``_create_reading_event`` (which
    ``project_reading_event``/``supersede_reading_event`` inherit).
    """
    if source_kind not in _SOURCE_KINDS:
        raise ValueError(
            f"source_kind {source_kind!r} is not registered in "
            "source_credibility.SOURCE_KIND_DEFAULTS — register it (neutral "
            "`None` for a machine feed) before projecting readings")


def _ensure_indicator(sdk: Any, spec: ReadingSpec) -> str:
    """Resolve the indicator Object by slug, creating it on first use.

    The slug IS the identity: a provider that re-derives the same metric must
    land on the same indicator, so a rename of the display name does not fork
    the reading history.

    ⛔ ANCHORED ON ``:Object``: the label IS what makes this a lookup rather than
    a whole-graph scan, and it is the label the creator writes (``_create_object``
    below). An unlabelled ``MATCH (o)`` was measurably slower and could not use
    the label index.
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (o:Object) WHERE o.objectKind = 'indicator' AND o.slug = $slug "
        "RETURN o.id LIMIT 1",
        params={"slug": spec.indicator_slug},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    created = sdk._create_object(
        spec.indicator_name, objectKind="indicator", slug=spec.indicator_slug)
    indicator_id = created.get("id")
    if not indicator_id:
        raise RuntimeError(
            f"failed to mint indicator {spec.indicator_slug!r}")
    return str(indicator_id)


def _wire_provenance(sdk: Any, *, source_url: str, source_kind: str,
                     event_id: str) -> None:
    """Upsert the ``:Source`` and wire ``(Source)-[:references]->(Event)``.

    Declared as a live-write lane: ``_create_source`` journals a
    ``SourceCreated`` record, so the lane is what the cache/projection guard
    expects (`#9124`).
    """
    from tortoise.projection import _live_write_scope

    with _live_write_scope("analytic_feed_provenance"):
        sdk._create_source(source_url, source_kind)
        sdk.link_entities("references", source_url, event_id,
                          entity_label="Event", source_kind=source_kind)


def project_indicator_reading(sdk: Any, spec: ReadingSpec) -> dict[str, Any]:
    """Project ONE single-value reading as an ``:Event``, idempotently.

    Returns ``{"created": bool, "event_id": str, "indicator_id": str}``.

    Idempotency is by ``origin_key``: the same key twice is the same reading, so
    a retried pass and a duplicate provider delivery both emit nothing new — the
    existing live reading is returned with ``created=False``.

    ⛔ NO NUMERIC ``:Point`` IS EVER CREATED. The reading is an ``:Event``
    ``(measurement)`` about an indicator ``:Object``; that is the whole point of
    the value shapes, and minting one Point per measurement is the graph bloat
    this foundation exists to avoid.
    """
    # ⛔ BEFORE ``_ensure_indicator`` and ``_create_event``: both write durably,
    # so a kind graded after them leaves a reading nothing can provenance.
    _require_registered_source_kind(spec.source_kind)
    indicator_id = _ensure_indicator(sdk, spec)

    existing = _find_live_event_id(sdk, "originKey", spec.origin_key)
    if existing is not None:
        return {"created": False, "event_id": existing,
                "indicator_id": indicator_id}

    event = sdk._create_event(
        f"{spec.indicator_slug} reading",
        "measurement",
        aboutObject=indicator_id,
        startedAt=spec.started_at,
        periodStart=spec.period_start,
        periodEnd=spec.period_end,
        definitionVersion=spec.definition_version,
        originKey=spec.origin_key,
        admissionScope=spec.admission_scope,
        **_coordinate_prop(spec.external_coordinate),
        **dict(spec.value_props),
    )
    event_id = event.get("id") or event.get("eventId")
    if not event_id:
        raise RuntimeError(
            f"failed to mint a reading Event for {spec.indicator_slug!r}")
    event_id = str(event_id)
    _wire_provenance(sdk, source_url=spec.source_url,
                     source_kind=spec.source_kind, event_id=event_id)
    return {"created": True, "event_id": event_id,
            "indicator_id": indicator_id}


# ── the bound-instance connector contract ───────────────────────────────────

class AnalyticFeedConnector:
    """The provider-agnostic half of one analytic connector instance.

    Subclasses set :attr:`source_type` and implement the provider HTTP/auth/map
    half; everything about staging, fencing, reading identity and provenance is
    here so it is written once (``#15910``/``#15899``).

    ``expected_generation`` is the fence this instance acts under. It is read
    once when the pass starts, RE-READ AND REFUSED before every write this
    class performs (``persist_snapshot_rows``, ``project_reading_event``,
    ``supersede_reading_event``, ``complete_snapshot_run``), and an ABSENT
    generation is refused rather than waved through — ``connector_update`` drops
    its predicate when the value is ``None``, which would PATCH every row.

    ⛔ THE CURSOR ADVANCE IS THE STRONG FENCE AND THE OTHER WRITES ARE NOT: the
    staging tables and the graph carry no ``config_generation`` column, so no
    predicate there can enforce the token the way ``connector_update``'s
    ``config_generation = $expected`` WHERE clause does. Those two writes
    therefore get a PRE-write re-read — it narrows the window to the write
    itself instead of closing it — and this paragraph states that rather than
    claiming a fence the resource does not enforce.
    """

    source_type: str = ""
    default_admission_scope: str = "org:default"

    def __init__(self, *, cp: Any, sdk: Any, org_id: str, connector_id: str,
                 expected_generation: int | None = None) -> None:
        self.cp = cp
        self.sdk = sdk
        self.org_id = org_id
        self.connector_id = connector_id
        self.expected_generation = expected_generation
        self._store = AnalyticFeedStore(cp)

    # -- config + fence --------------------------------------------------

    def load_connector_with_secret(self) -> dict:
        """The connector row INCLUDING ``credential_enc`` (still encrypted).

        ⛔ The value is returned ENCRYPTED: the caller decrypts with
        ``tortoise.crypto.decrypt_token``. Returning a decrypted credential here
        would put the plaintext through every intermediate frame, and a
        double-decrypt by a subclass that expected ciphertext fails loudly
        rather than silently authenticating with garbage.
        """
        row = sc.connector_by_id_with_secret(self.cp, self.org_id,
                                            self.connector_id)
        if row is None:
            raise LookupError(
                f"connector {self.connector_id!r} not found in org "
                f"{self.org_id!r}")
        return row

    def assert_generation_current(self) -> None:
        """Refresh the fence from the control plane and refuse if it moved.

        ⛔ THE LATCH PATH REFUSES TOO. Latching an ABSENT generation silently
        (``self.expected_generation = actual`` where ``actual is None``) answered
        "current" for a connector that had been deleted or disconnected, from one
        of the ten pinned contract methods a provider is told to call before an
        HTTP fetch. An unverifiable fence is not a fence, whichever path reaches
        it, so the refusal is shared rather than bypassed on the latch.
        """
        row = sc.connector_by_id(self.cp, self.org_id, self.connector_id)
        actual = None
        if row is not None and row.get("config_generation") is not None:
            actual = int(row["config_generation"])
        self._store._refuse_stale(
            org_id=self.org_id, connector_id=self.connector_id,
            expected=self.expected_generation, actual=actual)
        if self.expected_generation is None:
            self.expected_generation = actual

    def _generation(self) -> int:
        """The generation this pass writes under, RE-READ and refused.

        ⛔ A re-read, not a cached read: the fence has to be re-checked at the
        write, because a rotation that lands mid-pass would otherwise let the
        stale pass stage rows under a configuration that no longer exists.
        """
        self.assert_generation_current()
        if self.expected_generation is None:
            raise StaleConfigGenerationError(
                f"connector {self.connector_id!r} in org {self.org_id!r} "
                "carries no config_generation — refusing to write")
        return int(self.expected_generation)

    # -- snapshot lifecycle ---------------------------------------------

    def begin_snapshot_run(self, *, provider: str, period_start: str,
                           period_end: str, observed_at: str,
                           definition_version: str = "v1",
                           payload_hash: str = "",
                           watermark_cursor_snapshot: dict | None = None,
                           ) -> dict[str, Any]:
        """Open a snapshot run; returns ``{"run_id", "config_generation"}``."""
        if not payload_hash:
            raise ValueError(
                "begin_snapshot_run needs a payload_hash: a run whose digest is "
                "empty cannot be compared against a re-fetch, which is the "
                "reproducible half of a snapshot")
        generation = self._generation()
        connector = sc.connector_by_id(self.cp, self.org_id, self.connector_id)
        if connector is None:
            raise LookupError(
                f"connector {self.connector_id!r} not found in org "
                f"{self.org_id!r}")
        graph_id = connector.get("graph_id")
        if not graph_id:
            # ⛔ REFUSE, do not wave through: ``connector_snapshot_runs.
            # graph_id`` is ``TEXT NOT NULL``, and an empty string satisfies
            # NOT NULL while naming no graph — the row would look valid and
            # address nothing. Sibling ``_refuse_stale`` refuses an
            # unverifiable fence for the same reason; a staged run that names
            # no graph is a broken deployment, not a normal state.
            raise RuntimeError(
                f"connector {self.connector_id!r} in org {self.org_id!r} "
                "carries no graph_id, so a snapshot run cannot name the graph "
                "it stages for — refusing to open the run")
        run_id = self._store.begin_run(SnapshotRunSpec(
            org_id=self.org_id,
            graph_id=str(graph_id),
            connector_id=self.connector_id,
            config_generation=generation,
            provider=provider or self.source_type,
            period_start=period_start,
            period_end=period_end,
            payload_hash=payload_hash,
            observed_at=observed_at,
            definition_version=definition_version,
            watermark_cursor_snapshot=watermark_cursor_snapshot,
        ))
        return {"run_id": run_id, "config_generation": generation}

    def persist_snapshot_rows(
        self, *, run_id: str,
        rows: Sequence[SnapshotRowRecord | AnalyticSnapshotRow]) -> int:
        """Stage rows for ``run_id``; returns how many were written.

        ⛔ THE FENCE IS RE-CHECKED HERE, before the first row lands: the
        staging tables have no generation column, so this pre-write re-read is
        the only guard a rotation-during-a-pass gets on this surface.
        """
        self._generation()
        return self._store.write_rows(
            run_id, self.org_id, self.connector_id,
            self.source_type, rows)

    def complete_snapshot_run(self, *, run_id: str,
                              sync_cursor: Mapping[str, Any] | None) -> None:
        """Advance the cursor (fenced) and mark the run committed.

        ⛔ THE FENCE IS RE-READ HERE, like every sibling write: forwarding a
        ``None`` ``expected_generation`` straight through used to reach
        :meth:`AnalyticFeedStore.commit_run` as an ABSENT fence, so a caller that
        skipped ``begin_snapshot_run`` could commit unfenced. This method is part
        of the exported contract, so it refuses rather than degrades.
        """
        generation = self._generation()
        self._store.commit_run(
            run_id, org_id=self.org_id, connector_id=self.connector_id,
            expected_config_generation=generation,
            new_cursor=sync_cursor)

    def fail_snapshot_run(self, *, run_id: str, error: str) -> None:
        """Mark the run failed; the cursor is never advanced."""
        self._store.fail_run(
            run_id, org_id=self.org_id, connector_id=self.connector_id,
            error_msg=error,
            expected_config_generation=self.expected_generation)

    # -- reading lifecycle ----------------------------------------------

    def find_live_reading_for_key(self, snapshot_key: SnapshotKey) -> dict | None:
        """The live reading Event for a snapshot coordinate, or ``None``."""
        props = self._live_reading_props(snapshot_key.coordinate())
        if props is None:
            return None
        event_id = props.get("id")
        indicator_id = self._indicator_of(str(event_id)) if event_id else None
        return {
            "event_id": str(event_id) if event_id else None,
            "indicator_id": indicator_id,
            "revision": int(props.get("revision") or 1),
            "value_props": {
                k: v for k, v in props.items()
                if k in (QUANTITY_MINOR, QUANTITY_EXPONENT, "unit",
                         "amountMinor", "currency", "minorUnitExponent",
                         "basisPoints")
            },
        }

    def _live_reading_props(self, coordinate: str) -> dict | None:
        rows = self.sdk._get_proj().g.ro_query(
            "MATCH (e:Event) WHERE e.snapshotCoordinate = $coord "
            "AND (e.status IS NULL OR NOT (e.status IN $terminal)) "
            "RETURN properties(e) ORDER BY id(e) DESC LIMIT 1",
            params={"coord": coordinate, **_terminal_params()},
        ).result_set
        if not rows or not rows[0]:
            return None
        props = rows[0][0]
        return dict(props) if isinstance(props, Mapping) else None

    def _indicator_of(self, event_id: str) -> str | None:
        rows = self.sdk._get_proj().g.ro_query(
            "MATCH (e:Event)-[:aboutObject]->(o) WHERE e.id = $eid "
            "RETURN o.id LIMIT 1",
            params={"eid": event_id},
        ).result_set
        return str(rows[0][0]) if rows and rows[0] and rows[0][0] else None

    def _create_reading_event(self, *, reading: AnalyticReading,
                              snapshot_run_id: str, revision: int,
                              supersedes_event_id: str | None,
                              indicator_id: str) -> str:
        """Mint the ``:Event`` for one reading revision and wire provenance."""
        # ⛔ ONE HOME for the kind check: this is the door PR 2 / PR 3 actually
        # subclass (through ``project_reading_event``/``supersede_reading_event``),
        # and it used to be the only door that graded nothing — an unregistered
        # kind was written onto a ``:Source`` no reader can resolve a tier for.
        # Graded BEFORE ``_create_event`` so a refusal leaves nothing durable.
        _require_registered_source_kind(reading.source_kind)
        props: dict[str, Any] = {
            "startedAt": reading.started_at,
            "periodStart": reading.window_start,
            "periodEnd": reading.window_end,
            "observedAt": reading.observed_at,
            "definitionVersion": reading.definition_version,
            "snapshotCoordinate": reading.snapshot_key.coordinate(),
            "snapshotRunId": snapshot_run_id,
            "revision": revision,
            "payloadHash": reading.payload_hash,
            "admissionScope": reading.admission_scope,
            **_coordinate_prop(reading.external_coordinate),
        }
        if supersedes_event_id:
            props["supersedesEventId"] = supersedes_event_id
        props = {**props, **dict(reading.value_props)}
        event = self.sdk._create_event(
            f"{reading.indicator_slug} reading",
            "measurement",
            aboutObject=indicator_id,
            **props,
        )
        event_id = event.get("id") or event.get("eventId")
        if not event_id:
            raise RuntimeError(
                f"failed to mint a reading Event for "
                f"{reading.indicator_slug!r}")
        event_id = str(event_id)
        _wire_provenance(self.sdk, source_url=reading.source_uri,
                         source_kind=reading.source_kind, event_id=event_id)
        return event_id

    def project_reading_event(self, *, reading: AnalyticReading,
                              snapshot_run_id: str,
                              revision: int = 1) -> dict[str, Any]:
        """Project one reading revision (idempotent on coordinate + payload).

        ⛔ ONE LIVE READING PER COORDINATE. If a live reading already exists for
        this snapshot coordinate:

          * same ``payloadHash`` → it is returned, nothing is written (a retry
            or a duplicate delivery);
          * different ``payloadHash`` → the new revision SUPERSEDES it, because
            the only alternative is two live readings of one window, which would
            let a ``dwell`` count one measurement twice.

        A caller that already holds the old event id can drive that explicitly
        through :meth:`supersede_reading_event`.

        ⛔ THE FENCE IS RE-CHECKED BEFORE THE GRAPH WRITE: the graph carries no
        generation column, so a pre-write re-read is what a rotation-during-a-
        pass gets on this surface.
        """
        self._generation()
        existing = self._live_reading_props(reading.snapshot_key.coordinate())
        if existing is not None and existing.get("id"):
            old_event_id = str(existing["id"])
            stored_hash = existing.get("payloadHash")
            if stored_hash is not None and stored_hash == reading.payload_hash:
                return {
                    "event_id": old_event_id,
                    "indicator_id": self._indicator_of(old_event_id),
                    "revision": int(existing.get("revision") or 1),
                    "created": False,
                }
            return self.supersede_reading_event(
                old_event_id=old_event_id,
                old_revision=int(existing.get("revision") or 1),
                reading=reading,
                snapshot_run_id=snapshot_run_id,
            )

        indicator_id = _ensure_indicator(self.sdk, ReadingSpec(
            indicator_slug=reading.indicator_slug,
            indicator_name=reading.indicator_name,
            value_props=reading.value_props,
            started_at=reading.started_at,
            period_start=reading.window_start,
            period_end=reading.window_end,
            definition_version=reading.definition_version,
            source_url=reading.source_uri,
            source_kind=reading.source_kind,
            origin_key=reading.snapshot_key.coordinate(),
            admission_scope=reading.admission_scope,
        ))
        event_id = self._create_reading_event(
            reading=reading, snapshot_run_id=snapshot_run_id,
            revision=revision, supersedes_event_id=None,
            indicator_id=indicator_id)
        return {"event_id": event_id, "indicator_id": indicator_id,
                "revision": revision, "created": True}

    def supersede_reading_event(self, *, old_event_id: str, old_revision: int,
                                reading: AnalyticReading,
                                snapshot_run_id: str) -> dict[str, Any]:
        """Mint revision ``old_revision + 1`` and retire the predecessor.

        ⛔ The structural edge is wired EXPLICITLY — ``aboutEvent`` — because the
        journal replays a ``DirectEdgeCreated`` record for it, and ``create_entity``
        drops an ``aboutEvent=`` prop. Without that edge a rebuild would keep the
        retired reading's status but lose the fact that the new one replaced it.
        Nothing is DELETED: a correction is a new reading, and the history is
        what makes the correction auditable.

        ⛔ THE FENCE IS RE-CHECKED BEFORE THE GRAPH WRITE (see
        :meth:`project_reading_event`), and the ``aboutEvent`` edge below is
        what a rebuild replays — a prop would be dropped.
        """
        self._generation()
        indicator_id = self._indicator_of(old_event_id)
        if indicator_id is None:
            raise LookupError(
                f"reading {old_event_id!r} is not wired to an indicator, so it "
                "cannot be superseded correctly")
        new_event_id = self._create_reading_event(
            reading=reading, snapshot_run_id=snapshot_run_id,
            revision=old_revision + 1, supersedes_event_id=old_event_id,
            indicator_id=indicator_id)
        self.sdk.link_entities("aboutEvent", new_event_id, old_event_id)
        self.sdk.update_knowledge(
            old_event_id, status="superseded", supersededBy=new_event_id)
        return {"event_id": new_event_id, "indicator_id": indicator_id,
                "revision": old_revision + 1, "created": True}


# ── five-surface erasure ────────────────────────────────────────────────────

def _erase_tokens(external_coordinate: str,
                  scrub_tokens: Iterable[str]) -> set[str]:
    """Every spelling of the erased coordinate that must be scrubbed.

    The FULL coordinate plus its trailing resource id (``cus_erased`` out of
    ``stripe:acct_1:cus_erased``) — a cursor stores the provider's own id, not
    the coordinate the feed builds. A suffix shorter than four characters is
    dropped: at that length a blind substring scrub starts eating unrelated
    text.
    """
    tokens = {external_coordinate}
    _, sep, suffix = external_coordinate.rpartition(":")
    if sep and len(suffix) >= 4:
        tokens.add(suffix)
    tokens |= {t for t in scrub_tokens if t}
    return tokens


def _scrub(value: Any, tokens: set[str]) -> Any:
    """Recursively replace every token occurrence with :data:`ERASED_MARKER`.

    Tokens are applied LONGEST-FIRST so the result is deterministic: the full
    coordinate contains its own trailing resource id, and a set iteration order
    would otherwise decide which spelling is replaced first (either way nothing
    survives, but a fixed order is what makes the scrubbed value reproducible).
    """
    ordered = sorted(tokens, key=len, reverse=True)
    if isinstance(value, str):
        out = value
        for token in ordered:
            if token and token in out:
                out = out.replace(token, ERASED_MARKER)
        return out
    if isinstance(value, Mapping):
        return {k: _scrub(v, tokens) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, tokens) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub(v, tokens) for v in value)
    return value


def _contains_any(value: Any, tokens: set[str]) -> bool:
    if isinstance(value, str):
        return any(token and token in value for token in tokens)
    if isinstance(value, Mapping):
        return any(_contains_any(v, tokens) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_any(v, tokens) for v in value)
    return False


def erase_customer_pii(
    cp: Any,
    *,
    sdk: Any = None,
    org_id: str,
    connector_id: str,
    external_coordinate: str,
    graph_entity_ids: Iterable[str] = (),
    dead_letter_buffer: list | None = None,
    record_redact_cb: Callable[[str], None] | None = None,
    vector_purge_cb: Callable[[str], None] | None = None,
    scrub_tokens: Iterable[str] = (),
    reason: str = "gdpr_erasure",
) -> ErasureReport:
    """Erase one customer coordinate across ALL FIVE persistence surfaces.

    ⛔ NON-RESURRECTING, and that is the whole requirement (§4). The provider
    will re-deliver an erased customer on the next stale-cursor replay or full
    reconcile, and ``rebuild_all`` replays the journal — so the erasure has to
    write something DURABLE (a tombstone) and journal its graph deletions, not
    merely delete today's copies.

    The five surfaces:

    1. ``connector_snapshot_rows`` — deleted, and a durable tombstone recorded
       so the next delivery is skipped at the staging boundary.
    2. ``connector_snapshot_runs.watermark_cursor_snapshot`` — scrubbed (a run's
       cursor snapshot can name the customer).
    3. the graph/journal — matching entities deleted through ``sdk._delete_entity``
       (which JOURNALS the delete, so a rebuild does not resurrect them), plus an
       optional record-redaction callback.
    4. ``connectors.sync_cursor`` — scrubbed, or the next poll re-requests the
       erased customer.
    5. the dead-letter/retry buffer (entries dropped) and the vector/search index
       (purge callback).

    Every surface is idempotent: a second call finds less to do and reports it
    rather than failing.
    """
    tokens = _erase_tokens(external_coordinate, scrub_tokens)
    report = ErasureReport(external_coordinate=external_coordinate)

    # ── surface 1: staging rows + durable tombstone ─────────────────────
    report.snapshot_rows_deleted = sc.snapshot_rows_delete_by_coordinate(
        cp, org_id=org_id, connector_id=connector_id,
        external_coordinate=external_coordinate)
    report.tombstone_recorded = sc.erasure_tombstone_add(
        cp, org_id=org_id, connector_id=connector_id,
        external_coordinate=external_coordinate, reason=reason)

    # ── surface 2: run watermark cursors ────────────────────────────────
    for run in sc.snapshot_runs_list(cp, org_id=org_id,
                                     connector_id=connector_id, limit=1000):
        snapshot = run.get("watermark_cursor_snapshot")
        if not isinstance(snapshot, Mapping) or not _contains_any(snapshot, tokens):
            continue
        if sc.snapshot_run_update(
                cp, str(run["run_id"]), org_id=org_id,
                watermark_cursor_snapshot=_scrub(dict(snapshot), tokens)):
            report.runs_scrubbed += 1

    # ── surface 3: graph entities (journaled delete) ────────────────────
    entity_ids = {str(eid) for eid in graph_entity_ids if eid}
    if sdk is not None:
        rows = sdk._get_proj().g.ro_query(
            _ERASURE_COORDINATE_SWEEP,
            params={"coord": external_coordinate},
        ).result_set
        entity_ids |= {str(row[0]) for row in rows if row and row[0]}
        # ``_delete_entity`` JOURNALS the delete, so a later ``rebuild_all``
        # cannot resurrect the node from an earlier snapshot record.
        for entity_id in sorted(entity_ids):
            if sdk._delete_entity(entity_id):
                report.graph_entities_deleted += 1
    if record_redact_cb is not None:
        record_redact_cb(external_coordinate)
        report.record_redacted = True

    # ── surface 4: the sync cursor ──────────────────────────────────────
    connector = sc.connector_by_id(cp, org_id, connector_id)
    cursor = (connector or {}).get("sync_cursor")
    if isinstance(cursor, Mapping) and _contains_any(cursor, tokens):
        report.cursor_scrubbed = sc.connector_update(
            cp, org_id, connector_id, sync_cursor=_scrub(dict(cursor), tokens))

    # ── surface 5: dead-letter buffer + vector index ────────────────────
    if dead_letter_buffer is not None:
        kept = [entry for entry in dead_letter_buffer
                if not _contains_any(entry, tokens)]
        report.dead_letter_scrubbed = len(dead_letter_buffer) - len(kept)
        dead_letter_buffer[:] = kept
    if vector_purge_cb is not None:
        vector_purge_cb(external_coordinate)
        report.vector_purged = True

    return report
