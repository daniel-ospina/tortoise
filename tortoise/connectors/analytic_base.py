"""Shared provider-neutral analytic-feed engine: registration, staging,
fenced commit, reading projection, and five-surface erasure (#16575).

Provider-neutral base contract for analytic connectors:

* Runtime provider registry (:func:`register_analytic_provider`,
  :func:`registered_analytic_providers`, :func:`get_analytic_provider`,
  :func:`unregister_analytic_provider`, :func:`temporary_analytic_provider`,
  :func:`mount_analytic_routers`) — no provider names or optional provider
  imports live here.
* :class:`AnalyticFeedStore` — PII-minimized Postgres staging in
  ``connector_snapshot_runs`` / ``connector_snapshot_rows``, whole-batch raw-PII
  refusal, durable ``logical_source_key`` erasure tombstones, and atomic fenced
  commits via ``complete_connector_snapshot_run`` RPC.
* :func:`project_indicator_reading` and :class:`AnalyticFeedConnector` —
  idempotent single-value ``:Event`` readings about an indicator ``:Object``
  with ``:Source`` provenance, Ontology §3.2 append-and-retire (ZERO
  ``aboutEvent`` links between Events), and verified record write outcomes.
* :func:`erase_customer_pii` — five-surface, non-resurrecting erasure with
  pre-mutation scope validation, tombstone-first durability across connector
  disconnect/reconnect, keyset pagination past 1,000 rows/runs, and verified
  journaled graph deletion.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from tortoise import supabase_control as sc
from tortoise._record_errors import StaleSourceRevisionError
from tortoise.exceptions import WriteNotLandedError
from tortoise.live import _terminal_excluded, is_terminal_status
from tortoise.money import PAYLOAD_MAX_DEPTH, refuse_malformed_money
from tortoise.percent import refuse_malformed_percent
from tortoise.quantity import (
    QUANTITY_EXPONENT,
    QUANTITY_MINOR,
    refuse_malformed_quantity,
)
from tortoise.record_writer import RecordWriteOutcome
from tortoise.source_credibility import (
    SOURCE_KIND_DEFAULTS as _SOURCE_KINDS,
)
from tortoise.source_credibility import (
    register_source_kind_default as _register_source_kind_default,
)

__all__ = [
    "ERASED_MARKER",
    "FORBIDDEN_PII_KEYS",
    "AnalyticFeedConnector",
    "AnalyticFeedStore",
    "AnalyticReading",
    "AnalyticSnapshotRow",
    "ErasureReport",
    "IncompleteFeedProjectionError",
    "PiiInSnapshotError",
    "ReadingSpec",
    "SnapshotKey",
    "SnapshotRowRecord",
    "SnapshotRunSpec",
    "StaleConfigGenerationError",
    "StaleSourceRevisionError",
    "_effective_event_source_revision",
    "_parse_run_source_revision",
    "assert_coordinate_admitted",
    "canonical_sync_fields",
    "canonical_sync_props",
    "erase_customer_pii",
    "get_analytic_provider",
    "is_coordinate_tombstoned",
    "list_snapshot_runs",
    "mount_analytic_routers",
    "project_indicator_reading",
    "reconcile_erased_after_rebuild",
    "register_analytic_provider",
    "registered_analytic_providers",
    "stamp_canonical_record",
    "temporary_analytic_provider",
    "unregister_analytic_provider",
]

_logger = logging.getLogger(__name__)

#: Provider slug syntax matching migration 20261217020000.
_PROVIDER_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

#: Marker written where an erased token used to be in cursors/watermarks/errors.
ERASED_MARKER = "[ERASED]"

#: Canonical normalized raw-PII keys refused at any depth in staging payloads,
#: coordinates, and cursors.
FORBIDDEN_PII_KEYS: frozenset[str] = frozenset({
    "address",
    "shipping",
    "shipping_address",
    "shipping_phone",
    "customer_address",
    "customer_shipping",
    "customer_phone",
    "billing_address",
    "billing_phone",
    "billing_email",
    "phone",
    "phone_number",
    "email",
    "email_address",
    "customer_email",
    "card",
    "card_number",
    "raw_webhook",
    "invoice_pdf",
})

_BUILTIN_CONNECTOR_SLUGS: frozenset[str] = frozenset({
    "github",
    "slack",
    "linear",
    "google_drive",
    "confluence",
    "notion",
    "trello",
    "asana",
})

#: Keys that ``value_props`` on a reading may NEVER override.
_RESERVED_READING_KEYS: frozenset[str] = frozenset({
    "id",
    "eventId",
    "snapshotCoordinate",
    "originKey",
    "startedAt",
    "periodStart",
    "periodEnd",
    "observedAt",
    "lastVerifiedObservedAt",
    "retractedObservedAt",
    "definitionVersion",
    "admissionScope",
    "snapshotRunId",
    "retractedByRunId",
    "retractedReason",
    "sourceRevision",
    "lastVerifiedSourceRevision",
    "revision",
    "payloadHash",
    "status",
    "supersededBy",
    "supersedesEventId",
    "externalCoordinate",
    "aboutObject",
    "aboutEvent",
    "sourceUrl",
    "sourceKind",
    "props",
})

_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_NON_ALNUM_SEP = re.compile(r"[\s\-]+")

_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DATE_SHAPE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
_UUID_SHAPE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_FLOAT_SHAPE = re.compile(r"^-?\d+\.\d+$")
_PHONE_SHAPE = re.compile(r"^\+?[(\d][\d\s().\-]{5,}$")
_COORD_DELIM_RE = re.compile(r"[:/;,|]")
_ALLOWED_PII_TREE_TYPES = (
    type(None), bool, int, float, Decimal, str, list, tuple, Mapping,
)


class StaleConfigGenerationError(RuntimeError):
    """A worker acting on an old ``connectors.config_generation`` was refused."""


_RUN_SR_SUFFIX_RE = re.compile(r"\|sr=([1-9][0-9]*)\Z")


def _positive_exact_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 0
    return value


def _parse_run_source_revision(run_id: object) -> int:
    if not isinstance(run_id, str) or not run_id:
        return 0
    match = _RUN_SR_SUFFIX_RE.search(run_id)
    if not match:
        return 0
    try:
        val = int(match.group(1))
    except ValueError:
        return 0
    return val if val >= 1 else 0


def _effective_event_source_revision(props: Mapping[str, Any] | None) -> int:
    """Return the highest positive source revision carried by an Event property map."""
    if not isinstance(props, Mapping):
        return 0
    return max(
        _positive_exact_int(props.get("sourceRevision")),
        _positive_exact_int(props.get("lastVerifiedSourceRevision")),
        _parse_run_source_revision(props.get("snapshotRunId")),
        _parse_run_source_revision(props.get("retractedByRunId")),
    )


_UNIX_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_STRICT_ISO_UTC_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})"
    r"[Tt ](?P<hh>\d{2}):(?P<mi>\d{2})"
    r"(?::(?P<ss>\d{2})(?:\.(?P<frac>\d+))?)?"
    r"(?P<tz>[Zz]|[+-](?P<tzh>\d{2})(?::(?P<tzm_c>\d{2})(?::(?P<tzs_c>\d{2}))?|(?P<tzm_p>\d{2})(?P<tzs_p>\d{2})?)?)?$",
    re.ASCII,
)


def _parse_strict_iso_utc(raw: object) -> datetime | None:
    """Parse ISO-8601 timestamps strictly, matching :func:`_cypher_iso_utc_us_expr`."""
    if not isinstance(raw, str):
        return None
    s = raw.strip(" \t\n\r\x0b\x0c")
    if not s:
        return None
    m = _STRICT_ISO_UTC_RE.match(s)
    if m is None:
        return None
    y, mo, d = int(m.group("y")), int(m.group("m")), int(m.group("d"))
    hh, mi = int(m.group("hh")), int(m.group("mi"))
    ss = int(m.group("ss")) if m.group("ss") is not None else 0
    frac = m.group("frac")
    us = int((frac + "000000")[:6]) if frac else 0
    if not (0 <= hh <= 23 and 0 <= mi <= 59 and 0 <= ss <= 59):
        return None
    tz = m.group("tz") or ""
    offset_s = 0
    if tz and tz not in ("Z", "z"):
        tzh = int(m.group("tzh"))
        tzm_raw = m.group("tzm_c") if m.group("tzm_c") is not None else m.group("tzm_p")
        tzs_raw = m.group("tzs_c") if m.group("tzs_c") is not None else m.group("tzs_p")
        tzm = int(tzm_raw) if tzm_raw is not None else 0
        tzs = int(tzs_raw) if tzs_raw is not None else 0
        if not (0 <= tzh <= 23 and 0 <= tzm <= 59 and 0 <= tzs <= 59):
            return None
        sign = -1 if tz.startswith("-") else 1
        offset_s = sign * (tzh * 3600 + tzm * 60 + tzs)
    try:
        dt = datetime(y, mo, d, hh, mi, ss, us, tzinfo=UTC) - timedelta(seconds=offset_s)
    except (ValueError, OverflowError):
        return None
    return dt


def _iso_utc_us(raw: object) -> int | None:
    """Parse an ISO-8601 timestamp into integer UTC microseconds since Unix epoch."""
    dt = _parse_strict_iso_utc(raw)
    if dt is None:
        return None
    delta = dt - _UNIX_EPOCH_UTC
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _cypher_let(var: str, expr: str, body: str) -> str:
    return f"[{var} IN [{expr}] | {body}][0]"


def _cypher_run_sr_expr(prop: str) -> str:
    return _cypher_let(
        "_rs",
        f"CASE WHEN {prop} IS NULL THEN '' ELSE toString({prop}) END",
        _cypher_let(
            "_ps",
            "split(_rs, '|sr=')",
            _cypher_let(
                "_ls",
                "_ps[size(_ps) - 1]",
                _cypher_let(
                    "_li",
                    "toInteger(_ls)",
                    "CASE WHEN _rs <> '' AND _rs CONTAINS '|sr=' "
                    "AND size(_ps) >= 2 AND size(_ls) > 0 "
                    "AND left(_ls, 1) IN ['1','2','3','4','5','6','7','8','9'] "
                    "AND toString(_li) = _ls AND _li >= 1 "
                    "THEN _li ELSE 0 END",
                ),
            ),
        ),
    )


def _cypher_pos_int_expr(prop: str) -> str:
    return _cypher_let(
        "_pi",
        f"toInteger({prop})",
        f"CASE WHEN {prop} IS NOT NULL AND {prop} <> true AND {prop} <> false "
        f"AND _pi = {prop} AND NOT (toString({prop}) CONTAINS '.') "
        f"AND NOT (toString({prop}) CONTAINS 'e') AND NOT (toString({prop}) CONTAINS 'E') "
        "AND _pi >= 1 THEN _pi ELSE 0 END",
    )


def _cypher_effective_event_source_revision(alias: str = "n") -> str:
    """OpenCypher expression matching :func:`_effective_event_source_revision` (no regex)."""
    r1 = _cypher_pos_int_expr(f"{alias}.sourceRevision")
    r2 = _cypher_pos_int_expr(f"{alias}.lastVerifiedSourceRevision")
    r3 = _cypher_run_sr_expr(f"{alias}.snapshotRunId")
    r4 = _cypher_run_sr_expr(f"{alias}.retractedByRunId")
    return f"reduce(_mx = 0, _rv IN [{r1}, {r2}, {r3}, {r4}] | CASE WHEN _rv > _mx THEN _rv ELSE _mx END)"


def _cypher_event_not_terminal(alias: str) -> str:
    """OpenCypher predicate: Event is non-terminal on both ``status`` and ``eventStatus``."""
    from tortoise.live import TERMINAL_EXCLUDED_STATUSES, _terminal_excluded

    ev_st_chain = " AND ".join(
        f"{alias}.eventStatus <> '{s}'" for s in sorted(TERMINAL_EXCLUDED_STATUSES)
    )
    return f"({_terminal_excluded(f'{alias}.status')} AND ({alias}.eventStatus IS NULL OR ({ev_st_chain})))"


def _build_atomic_event_monotonic_cypher(
    alias: str,
    props_map: Mapping[str, Any],
    *,
    is_replay: bool,
    allow_zero_in_eff_stale: bool,
) -> tuple[str, list[str], dict[str, Any]]:
    """Build single-statement atomic monotonicity WITH/SET clauses and params for an Event node."""
    from tortoise.live import TERMINAL_EXCLUDED_STATUSES, is_terminal_status

    obs_keys = ("observedAt", "lastVerifiedObservedAt", "retractedObservedAt")
    rev_keys = ("sourceRevision", "lastVerifiedSourceRevision")
    run_keys = ("snapshotRunId", "retractedByRunId")
    in_eff = _effective_event_source_revision(props_map)
    in_term = bool(
        is_terminal_status(
            props_map.get("status"),
            bool(props_map.get("outdated")),
            is_closed=props_map.get("isClosed"),
            stage_slot=props_map.get("pipelineSlot"),
        )
        or is_terminal_status(
            props_map.get("eventStatus"),
            False,
            is_closed=props_map.get("isClosed"),
            stage_slot=props_map.get("pipelineSlot"),
        )
        or props_map.get("supersededBy")
    )
    in_status_term = bool(
        "status" in props_map
        and is_terminal_status(props_map.get("status"), False, is_closed=None, stage_slot=None)
    )
    in_ev_status_term = bool(
        "eventStatus" in props_map
        and is_terminal_status(props_map.get("eventStatus"), False, is_closed=None, stage_slot=None)
    )
    has_mono_key = any(k in props_map for k in (*obs_keys, *rev_keys, *run_keys))
    in_has_analytic = bool(props_map.get("snapshotCoordinate") or has_mono_key)

    ev_st_chain = " AND ".join(
        f"{alias}.eventStatus <> '{s}'" for s in sorted(TERMINAL_EXCLUDED_STATUSES)
    )
    cur_is_analytic = (
        f"({alias}.snapshotCoordinate IS NOT NULL "
        + " ".join(f"OR {alias}.{k} IS NOT NULL" for k in (*obs_keys, *rev_keys, *run_keys))
        + " OR $__in_has_analytic)"
    )
    cur_term_expr = (
        f"((NOT ({_cypher_event_not_terminal(alias)})) OR coalesce({alias}.supersededBy, '') <> '')"
    )
    cur_ev_st_term_expr = f"({alias}.eventStatus IS NOT NULL AND NOT ({ev_st_chain}))"
    cur_eff_expr = _cypher_effective_event_source_revision(alias)
    stale_expr = (
        "(_cur_eff > 0 AND $__in_eff < _cur_eff)"
        if allow_zero_in_eff_stale
        else "(_cur_eff > 0 AND $__in_eff > 0 AND $__in_eff < _cur_eff)"
    )
    with_clause = (
        f"WITH {alias}, "
        f"({cur_is_analytic}) AS _is_analytic, "
        f"({cur_term_expr}) AS _cur_term, "
        f"({cur_ev_st_term_expr}) AS _cur_ev_status_term, "
        f"({cur_eff_expr}) AS _cur_eff "
        f"WITH {alias}, _cur_term, _cur_ev_status_term, "
        "(_is_analytic AND ($__is_replay OR $__has_mono_key OR _cur_eff > 0 OR $__in_eff > 0)) AS _guard_active, "
        f"({stale_expr}) AS _stale_rev "
        f"WITH {alias}, _cur_term, _cur_ev_status_term, _guard_active, "
        "((NOT _guard_active) OR ((NOT (_cur_term AND NOT $__in_term)) AND NOT _stale_rev)) AS _allow_full "
    )

    params: dict[str, Any] = {
        "__is_replay": bool(is_replay),
        "__has_mono_key": has_mono_key,
        "__in_has_analytic": in_has_analytic,
        "__in_eff": in_eff,
        "__in_term": in_term,
        "__in_status_term": in_status_term,
        "__in_ev_status_term": in_ev_status_term,
    }
    plain_props: dict[str, Any] = {}
    set_clauses: list[str] = []

    for k, v in props_map.items():
        if k in obs_keys:
            pk = f"__m_obs_{k}"
            if v is None:
                set_clauses.append(
                    f"{alias}.{k} = CASE WHEN NOT _guard_active THEN NULL ELSE {alias}.{k} END"
                )
            else:
                params[pk] = v
                in_us = _iso_utc_us(v)
                if in_us is None:
                    set_clauses.append(
                        f"{alias}.{k} = CASE WHEN NOT _guard_active OR {alias}.{k} IS NULL "
                        f"THEN ${pk} ELSE {alias}.{k} END"
                    )
                else:
                    pk_us = f"__m_obs_us_{k}"
                    params[pk_us] = in_us
                    ex_us_expr = _cypher_iso_utc_us_expr(f"{alias}.{k}")
                    set_clauses.append(
                        f"{alias}.{k} = CASE WHEN NOT _guard_active OR {alias}.{k} IS NULL "
                        f"OR ({ex_us_expr}) IS NULL OR ${pk_us} > ({ex_us_expr}) "
                        f"THEN ${pk} ELSE {alias}.{k} END"
                    )
        elif k in rev_keys:
            pk = f"__m_rev_{k}"
            params[pk] = v
            ex_int_expr = _cypher_pos_int_expr(f"{alias}.{k}")
            if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                set_clauses.append(
                    f"{alias}.{k} = CASE WHEN _allow_full AND ((NOT _guard_active) "
                    f"OR ({ex_int_expr}) = 0 OR ${pk} > ({ex_int_expr})) "
                    f"THEN ${pk} ELSE {alias}.{k} END"
                )
            else:
                set_clauses.append(
                    f"{alias}.{k} = CASE WHEN _allow_full AND ((NOT _guard_active) "
                    f"OR ({ex_int_expr}) = 0) THEN ${pk} ELSE {alias}.{k} END"
                )
        elif k in run_keys:
            pk = f"__m_run_{k}"
            pk_sr = f"__m_run_sr_{k}"
            params[pk] = v
            params[pk_sr] = _parse_run_source_revision(v)
            ex_sr_expr = _cypher_run_sr_expr(f"{alias}.{k}")
            set_clauses.append(
                f"{alias}.{k} = CASE WHEN _allow_full AND ((NOT _guard_active) "
                f"OR NOT (({ex_sr_expr}) > 0 AND ${pk_sr} < ({ex_sr_expr}))) "
                f"THEN ${pk} ELSE {alias}.{k} END"
            )
        elif k == "status":
            params["__in_status"] = v
            set_clauses.append(
                f"{alias}.status = CASE WHEN _allow_full AND ((NOT _guard_active) "
                f"OR (NOT _cur_term) OR $__in_status_term) THEN $__in_status ELSE {alias}.status END"
            )
        elif k == "eventStatus":
            params["__in_ev_status"] = v
            set_clauses.append(
                f"{alias}.eventStatus = CASE WHEN _allow_full AND ((NOT _guard_active) "
                f"OR (NOT _cur_ev_status_term) OR $__in_ev_status_term) "
                f"THEN $__in_ev_status ELSE {alias}.eventStatus END"
            )
        else:
            plain_props[k] = v

    if plain_props:
        for idx, (k, v) in enumerate(plain_props.items()):
            pk = f"__m_p_{idx}"
            params[pk] = v
            safe_k = (
                k
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
                else f"`{k.replace('`', '``')}`"
            )
            set_clauses.append(
                f"{alias}.{safe_k} = CASE WHEN _allow_full THEN ${pk} ELSE {alias}.{safe_k} END"
            )
    return with_clause, set_clauses, params


def _cypher_iso_utc_us_expr(prop: str) -> str:
    """OpenCypher Howard Hinnant UTC-microsecond parser matching :func:`_iso_utc_us` (no regex/datetime())."""
    body = _cypher_let(
        "_y", "coalesce(toInteger(substring(_s, 0, 4)), 0)",
        _cypher_let(
            "_m", "coalesce(toInteger(substring(_s, 5, 2)), 0)",
            _cypher_let(
                "_d", "coalesce(toInteger(substring(_s, 8, 2)), 0)",
                _cypher_let(
                    "_hh", "coalesce(toInteger(substring(_s, 11, 2)), -1)",
                    _cypher_let(
                        "_mi", "coalesce(toInteger(substring(_s, 14, 2)), -1)",
                        _cypher_let(
                            "_tl", "substring(_s, 16)",
                            _cypher_let(
                                "_hs", "left(_tl, 1) = ':'",
                                _cypher_let(
                                    "_ss", "CASE WHEN _hs THEN coalesce(toInteger(substring(_tl, 1, 2)), -1) ELSE 0 END",
                                    _cypher_let(
                                        "_as", "CASE WHEN _hs THEN substring(_tl, 3) ELSE _tl END",
                                        _cypher_let(
                                            "_hd", "left(_as, 1) = '.'",
                                            _cypher_let(
                                                "_nd", "substring(_as, 1)",
                                                _cypher_let(
                                                    "_fl",
                                                    "size(split(replace(replace(replace(_nd, 'z', 'Z'), '+', 'Z'), '-', 'Z'), 'Z')[0])",
                                                    _cypher_let(
                                                        "_fs", "substring(_nd, 0, _fl)",
                                                        _cypher_let(
                                                            "_us",
                                                            "CASE WHEN _hd THEN (CASE WHEN _hs AND _fl >= 1 AND reduce(_fok = true, _fi IN range(0, _fl - 1) | "
                                                            "_fok AND substring(_fs, _fi, 1) IN ['0','1','2','3','4','5','6','7','8','9']) "
                                                            "THEN toInteger(left(_fs + '000000', 6)) ELSE -1 END) ELSE 0 END",
                                                            _cypher_let(
                                                                "_tzp", "CASE WHEN _hd THEN substring(_nd, _fl) ELSE _as END",
                                                                _cypher_let(
                                                                    "_tzs", "left(_tzp, 1)",
                                                                    _cypher_let(
                                                                        "_tzb", "substring(_tzp, 1)",
                                                                        _cypher_let(
                                                                            "_tzh", "coalesce(toInteger(substring(_tzb, 0, 2)), -1)",
                                                                            _cypher_let(
                                                                                "_tzms",
                                                                                "CASE WHEN size(_tzb) = 2 THEN '00' "
                                                                                "WHEN size(_tzb) IN [5, 8] AND substring(_tzb, 2, 1) = ':' "
                                                                                "THEN substring(_tzb, 3, 2) "
                                                                                "WHEN size(_tzb) IN [4, 6] THEN substring(_tzb, 2, 2) "
                                                                                "ELSE '' END",
                                                                                _cypher_let(
                                                                                    "_tzm", "coalesce(toInteger(_tzms), -1)",
                                                                                    _cypher_let(
                                                                                        "_tzss",
                                                                                        "CASE WHEN size(_tzb) = 8 AND substring(_tzb, 2, 1) = ':' AND substring(_tzb, 5, 1) = ':' "
                                                                                        "THEN substring(_tzb, 6, 2) "
                                                                                        "WHEN size(_tzb) = 6 THEN substring(_tzb, 4, 2) "
                                                                                        "ELSE '00' END",
                                                                                        _cypher_let(
                                                                                            "_tzsec", "coalesce(toInteger(_tzss), -1)",
                                                                                            _cypher_let(
                                                                                                "_tzo",
                                                                                                "CASE WHEN _tzp = '' OR _tzp IN ['Z','z'] THEN 0 "
                                                                                                "WHEN (_tzs IN ['+','-']) "
                                                                                                "AND (size(_tzb) = 2 "
                                                                                                "OR (size(_tzb) = 4) "
                                                                                                "OR (size(_tzb) = 5 AND substring(_tzb, 2, 1) = ':') "
                                                                                                "OR (size(_tzb) = 6) "
                                                                                                "OR (size(_tzb) = 8 AND substring(_tzb, 2, 1) = ':' AND substring(_tzb, 5, 1) = ':')) "
                                                                                                "AND _tzh >= 0 AND _tzh <= 23 AND _tzm >= 0 AND _tzm <= 59 AND _tzsec >= 0 AND _tzsec <= 59 "
                                                                                                "AND toString(100 + _tzh) = '1' + substring(_tzb, 0, 2) "
                                                                                                "AND toString(100 + _tzm) = '1' + _tzms "
                                                                                                "AND toString(100 + _tzsec) = '1' + _tzss "
                                                                                                "THEN (CASE WHEN _tzs = '-' THEN -1 ELSE 1 END) * (_tzh * 3600 + _tzm * 60 + _tzsec) "
                                                                                                "ELSE NULL END",
                                                                                        _cypher_let(
                                                                                            "_lp", "((_y % 4 = 0 AND _y % 100 <> 0) OR _y % 400 = 0)",
                                                                                            _cypher_let(
                                                                                                "_dok",
                                                                                                "((_m IN [1,3,5,7,8,10,12] AND _d <= 31) "
                                                                                                "OR (_m IN [4,6,9,11] AND _d <= 30) "
                                                                                                "OR (_m = 2 AND _d <= CASE WHEN _lp THEN 29 ELSE 28 END))",
                                                                                                _cypher_let(
                                                                                                    "_y2", "CASE WHEN _m <= 2 THEN _y - 1 ELSE _y END",
                                                                                                    _cypher_let(
                                                                                                        "_era", "_y2 / 400",
                                                                                                        _cypher_let(
                                                                                                            "_yoe", "_y2 - _era * 400",
                                                                                                            _cypher_let(
                                                                                                                "_mp", "CASE WHEN _m > 2 THEN _m - 3 ELSE _m + 9 END",
                                                                                                                _cypher_let(
                                                                                                                    "_doy", "(153 * _mp + 2) / 5 + _d - 1",
                                                                                                                    _cypher_let(
                                                                                                                        "_doe", "_yoe * 365 + _yoe / 4 - _yoe / 100 + _doy",
                                                                                                                        _cypher_let(
                                                                                                                            "_days", "_era * 146097 + _doe - 719468",
                                                                                                                            _cypher_let(
                                                                                                                                "_ts_us", "((_days * 86400 + _hh * 3600 + _mi * 60 + _ss - _tzo) * 1000000 + _us)",
                                                                                                                                "CASE WHEN size(_s) >= 16 "
                                                                                                                                "AND substring(_s, 4, 1) = '-' AND substring(_s, 7, 1) = '-' "
                                                                                                                                "AND substring(_s, 10, 1) IN ['T','t',' '] AND substring(_s, 13, 1) = ':' "
                                                                                                                                "AND _y >= 1 AND _y <= 9999 AND _m >= 1 AND _m <= 12 AND _d >= 1 AND _dok "
                                                                                                                                "AND _hh >= 0 AND _hh <= 23 AND _mi >= 0 AND _mi <= 59 AND _ss >= 0 AND _ss <= 59 "
                                                                                                                                "AND toString(10000 + _y) = '1' + substring(_s, 0, 4) "
                                                                                                                                "AND toString(100 + _m) = '1' + substring(_s, 5, 2) "
                                                                                                                                "AND toString(100 + _d) = '1' + substring(_s, 8, 2) "
                                                                                                                                "AND toString(100 + _hh) = '1' + substring(_s, 11, 2) "
                                                                                                                                "AND toString(100 + _mi) = '1' + substring(_s, 14, 2) "
                                                                                                                                "AND _us >= 0 AND _tzo IS NOT NULL "
                                                                                                                                "AND (NOT _hs OR (size(_tl) >= 3 AND toString(100 + _ss) = '1' + substring(_tl, 1, 2))) "
                                                                                                                                "AND _ts_us >= -62135596800000000 AND _ts_us <= 253402300799999999 "
                                                                                                                                "THEN _ts_us "
                                                                                                                                "ELSE NULL END",
                                                                                                                            ),
                                                                                                                                ),
                                                                                                                            ),
                                                                                                                        ),
                                                                                                                    ),
                                                                                                                ),
                                                                                                            ),
                                                                                                        ),
                                                                                                    ),
                                                                                                ),
                                                                                            ),
                                                                                        ),
                                                                                    ),
                                                                                ),
                                                                            ),
                                                                        ),
                                                                    ),
                                                                ),
                                                            ),
                                                        ),
                                                    ),
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    _ascii_ws = "[' ', '\\t', '\\n', '\\r', '\x0b', '\x0c']"
    _stripped = _cypher_let(
        "_raw",
        f"CASE WHEN {prop} IS NULL THEN '' ELSE toString({prop}) END",
        _cypher_let(
            "_nzi",
            f"CASE WHEN size(_raw) = 0 THEN [] ELSE [_i IN range(0, size(_raw) - 1) WHERE NOT (substring(_raw, _i, 1) IN {_ascii_ws})] END",
            _cypher_let(
                "_st",
                "coalesce(_nzi[0], 0)",
                _cypher_let(
                    "_en",
                    "coalesce(_nzi[size(_nzi) - 1], -1)",
                    "CASE WHEN size(_nzi) = 0 THEN '' ELSE substring(_raw, _st, _en - _st + 1) END",
                ),
            ),
        ),
    )
    return _cypher_let("_s", _stripped, body)


class PiiInSnapshotError(ValueError):
    """A snapshot row, coordinate, or cursor carried raw PII and was refused."""


class IncompleteFeedProjectionError(WriteNotLandedError):
    """A reading projection or erasure write did not land in the durable store.

    Subclasses :class:`tortoise.exceptions.WriteNotLandedError` so callers
    handling either class observe refused or unapplied record writes before any
    predecessor retirement or cursor commit can proceed.
    """

    def __init__(
        self,
        message: str,
        *,
        operation: str = "analytic_feed",
        target_id: str = "",
        graph: str | None = None,
        record_committed: bool = False,
        destroy_verified: bool | None = None,
        reason: str | None = None,
    ) -> None:
        Exception.__init__(self, message)
        self.point_id = target_id
        self.target_id = target_id
        self.graph = graph
        self.operation = operation
        self.record_committed = record_committed
        self.destroy_verified = destroy_verified
        self.reason = reason


# ── value objects ───────────────────────────────────────────────────────────

def _require_exact_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive exact int, got {value!r}")
    return value


def _validate_reading_value_props(value_props: Mapping[str, Any]) -> None:
    """Enforce a single unambiguous value shape and protect reserved props."""
    if not isinstance(value_props, Mapping):
        raise ValueError(
            f"value_props must be a mapping, got {type(value_props).__name__}")
    reserved = sorted(_RESERVED_READING_KEYS & {str(k) for k in value_props})
    if reserved:
        raise ValueError(
            f"value_props cannot override reserved reading keys: {reserved}")

    has_scalar = "value" in value_props and value_props["value"] is not None
    has_quantity = any(
        k in value_props and value_props[k] is not None
        for k in (QUANTITY_MINOR, QUANTITY_EXPONENT)
    )
    has_money = any(
        k in value_props and value_props[k] is not None
        for k in ("amountMinor", "currency", "minorUnitExponent")
    )
    has_percent = (
        "basisPoints" in value_props and value_props["basisPoints"] is not None
    )

    active = [
        name for name, present in (
            ("scalar", has_scalar),
            ("quantity", has_quantity),
            ("money", has_money),
            ("percent", has_percent),
        ) if present
    ]
    if not active:
        raise ValueError(
            "value_props must carry exactly one value shape "
            "(quantity, money, percent, or scalar 'value')")
    if len(active) > 1:
        raise ValueError(
            f"value_props carries conflicting value shapes {active} — "
            "a reading must declare a single unambiguous value")

    if has_quantity:
        refuse_malformed_quantity(value_props, door="analytic_feed")
    elif has_money:
        refuse_malformed_money(value_props, door="analytic_feed")
    elif has_percent:
        refuse_malformed_percent(value_props, door="analytic_feed")
    elif has_scalar:
        val = value_props["value"]
        if isinstance(val, bool) or not isinstance(val, (int, float, Decimal)):
            raise ValueError(
                f"scalar reading value must be a finite number, got {val!r}")
        if isinstance(val, Decimal):
            if not val.is_finite():
                raise ValueError(f"scalar reading value must be finite, got {val!r}")
        else:
            try:
                fval = float(val)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"scalar reading value must be a finite number, got {val!r}"
                ) from exc
            if not math.isfinite(fval):
                raise ValueError(f"scalar reading value must be finite, got {val!r}")


@dataclass(frozen=True)
class SnapshotRunSpec:
    """Everything one staged snapshot run records."""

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

    def __post_init__(self) -> None:
        _require_exact_positive_int(self.config_generation, "config_generation")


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
    """Provider-facing spelling of a staging row (convertible to a record)."""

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
    """One single-value indicator reading to project.

    ``origin_key`` is the idempotency identity: the same logical observation
    twice is the same reading, so retries or credential rotations emit nothing
    new.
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
    external_coordinate: str | None = None
    connector_id: str | None = None
    logical_source_key: str | None = None

    def __post_init__(self) -> None:
        _validate_reading_value_props(self.value_props)


@dataclass(frozen=True)
class SnapshotKey:
    """Logical identity of one metric within one window and definition version.

    ``config_generation`` is optional fencing metadata ONLY and is deliberately
    EXCLUDED from :meth:`coordinate`: rotating credentials bumps
    ``config_generation`` without changing the logical observation, so a
    rotation must NEVER duplicate a live reading or inflate dwell count.
    Changing ``definition_version`` DOES produce a distinct coordinate so a new
    metric definition starts a distinct series.
    """

    connector_id: str
    metric_key: str
    window_start: str
    window_end: str
    definition_version: str = "v1"
    logical_source_key: str | None = None
    config_generation: int | None = None

    def __post_init__(self) -> None:
        if self.config_generation is not None:
            _require_exact_positive_int(self.config_generation, "config_generation")

    def logical_binding(self) -> str:
        return self.logical_source_key or self.connector_id

    def coordinate(self) -> str:
        return (
            f"{self.logical_binding()}:{self.metric_key}:"
            f"{self.definition_version}:{self.window_start}:{self.window_end}"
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
    external_coordinate: str | None = None
    value_kind: str = "quantity"
    numeric_value: float | None = None
    unit: str | None = None

    def __post_init__(self) -> None:
        _validate_reading_value_props(self.value_props)
        if self.numeric_value is not None:
            if isinstance(self.numeric_value, bool):
                raise ValueError(
                    f"numeric_value must be finite when supplied, got "
                    f"{self.numeric_value!r}")
            try:
                fnum = float(self.numeric_value)
            except (OverflowError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"numeric_value must be finite when supplied, got "
                    f"{self.numeric_value!r}") from exc
            if not math.isfinite(fnum):
                raise ValueError(
                    f"numeric_value must be finite when supplied, got "
                    f"{self.numeric_value!r}")
        if self.snapshot_key.definition_version != self.definition_version:
            object.__setattr__(
                self,
                "snapshot_key",
                replace(self.snapshot_key,
                        definition_version=self.definition_version),
            )


@dataclass
class ErasureReport:
    """What one five-surface erasure actually performed."""

    external_coordinate: str
    logical_source_key: str = ""
    snapshot_rows_deleted: int = 0
    tombstone_recorded: bool = False
    runs_scrubbed: int = 0
    graph_entities_deleted: int = 0
    cursor_scrubbed: bool = False
    error_scrubbed: bool = False
    dead_letter_scrubbed: int = 0
    vector_purged: bool = False
    record_redacted: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "external_coordinate": self.external_coordinate,
            "logical_source_key": self.logical_source_key,
            "snapshot_rows_deleted": self.snapshot_rows_deleted,
            "tombstone_recorded": self.tombstone_recorded,
            "runs_scrubbed": self.runs_scrubbed,
            "graph_entities_deleted": self.graph_entities_deleted,
            "cursor_scrubbed": self.cursor_scrubbed,
            "error_scrubbed": self.error_scrubbed,
            "dead_letter_scrubbed": self.dead_letter_scrubbed,
            "vector_purged": self.vector_purged,
            "record_redacted": self.record_redacted,
        }


# ── runtime provider registry (zero provider-specific names) ───────────────

_PROVIDERS: dict[str, dict[str, Any]] = {}
_MOUNTED_STATE_ATTR = "analytic_router_prefixes"


def _validate_provider_slug(source_type: Any) -> str:
    if not isinstance(source_type, str) or not _PROVIDER_SLUG_RE.fullmatch(source_type):
        raise ValueError(
            f"invalid analytic provider source_type {source_type!r} — "
            "must match ^[a-z][a-z0-9_]{1,63}$")
    return source_type


def register_analytic_provider(
    source_type: str,
    *,
    connector_cls: type | None = None,
    router_factory: Callable[[], Any] | None = None,
    source_kinds: Iterable[str] = (),
    supports_oauth: bool = False,
    oauth_handler: Callable[..., Any] | None = None,
) -> None:
    """Register one analytic provider at runtime.

    Refuses invalid slugs and duplicate registrations (never silently overwrites).
    Registers any declared ``source_kinds`` as neutral defaults in
    :mod:`tortoise.source_credibility`.
    """
    slug = _validate_provider_slug(source_type)
    if slug in _BUILTIN_CONNECTOR_SLUGS:
        raise ValueError(
            f"cannot register built-in connector slug {slug!r} as an analytic provider")
    if slug in _PROVIDERS:
        raise ValueError(
            f"analytic provider {slug!r} is already registered — refusing "
            "duplicate registration rather than silently overwriting it")
    if isinstance(source_kinds, str):
        raise ValueError(
            "source_kinds must be an iterable of kind strings, not a bare str")

    validated_kinds: list[str] = []
    for kind in source_kinds:
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError(
                f"invalid source_kind {kind!r} for provider {slug!r} — "
                "must be a non-empty string")
        clean = kind.strip()
        validated_kinds.append(clean)

    added_kinds: list[str] = []
    for kind in validated_kinds:
        if kind not in _SOURCE_KINDS:
            added_kinds.append(kind)
            _register_source_kind_default(kind, None)

    _PROVIDERS[slug] = {
        "source_type": slug,
        "connector_cls": connector_cls,
        "router_factory": router_factory,
        "source_kinds": tuple(validated_kinds),
        "supports_oauth": bool(supports_oauth),
        "oauth_handler": oauth_handler,
        "_added_source_kinds": tuple(added_kinds),
    }


def registered_analytic_providers() -> frozenset[str]:
    """The frozenset of currently registered analytic provider slugs."""
    return frozenset(_PROVIDERS)


def get_analytic_provider(source_type: str) -> dict[str, Any] | None:
    """Read a shallow copy of one registered provider descriptor, or ``None``."""
    entry = _PROVIDERS.get(source_type)
    if entry is None:
        return None
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def unregister_analytic_provider(source_type: str) -> bool:
    """Remove a registered analytic provider and any source kinds it added."""
    entry = _PROVIDERS.pop(source_type, None)
    if entry is None:
        return False
    still_claimed = {
        kind
        for other in _PROVIDERS.values()
        for kind in other.get("source_kinds", ())
    }
    for kind in entry.get("_added_source_kinds", ()):
        if kind not in still_claimed:
            _SOURCE_KINDS.pop(kind, None)
    return True


@contextlib.contextmanager
def temporary_analytic_provider(
    source_type: str,
    *,
    connector_cls: type | None = None,
    router_factory: Callable[[], Any] | None = None,
    source_kinds: Iterable[str] = (),
    supports_oauth: bool = False,
    oauth_handler: Callable[..., Any] | None = None,
) -> Iterator[str]:
    """Context manager registering an analytic provider for isolated tests."""
    register_analytic_provider(
        source_type,
        connector_cls=connector_cls,
        router_factory=router_factory,
        source_kinds=source_kinds,
        supports_oauth=supports_oauth,
        oauth_handler=oauth_handler,
    )
    try:
        yield source_type
    finally:
        unregister_analytic_provider(source_type)


def _join_route_prefix(prefix: str, path: str) -> str:
    clean_prefix = prefix.rstrip("/")
    if clean_prefix:
        if not path:
            full_path = clean_prefix
        elif path.startswith("/"):
            full_path = f"{clean_prefix}{path}"
        else:
            full_path = f"{clean_prefix}/{path}"
    else:
        full_path = path
    if len(full_path) > 1:
        full_path = full_path.rstrip("/")
    return full_path


def _collect_route_signatures(
    routes: Iterable[Any],
    *,
    prefix: str,
    sigs: list[tuple[str, str]],
) -> None:
    for route in routes:
        effective_contexts = getattr(route, "effective_route_contexts", None)
        original_router = getattr(route, "original_router", None)
        include_context = getattr(route, "include_context", None)
        include_prefix = getattr(include_context, "prefix", "") or ""

        # FastAPI 0.141+ wraps included routers on app.routes instead of
        # flattening their APIRoutes; expand their effective route contexts.
        if callable(effective_contexts):
            contexts = list(effective_contexts())
            if contexts:
                for context in contexts:
                    target = getattr(context, "starlette_route", None) or context
                    _collect_route_signatures([target], prefix=prefix, sigs=sigs)
                continue

        if original_router is not None:
            nested_prefix = (
                _join_route_prefix(prefix, include_prefix)
                if include_prefix else prefix
            )
            _collect_route_signatures(
                getattr(original_router, "routes", ()),
                prefix=nested_prefix,
                sigs=sigs,
            )
            continue

        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        nested_routes = getattr(route, "routes", None)

        if isinstance(path, str) and methods:
            full_path = _join_route_prefix(prefix, path)
            for method in sorted(methods):
                sigs.append((str(method).upper(), full_path))

        if nested_routes is not None:
            nested_prefix = (
                _join_route_prefix(prefix, path)
                if isinstance(path, str) else prefix
            )
            _collect_route_signatures(
                nested_routes,
                prefix=nested_prefix,
                sigs=sigs,
            )


def _route_signatures(routes: Iterable[Any], *, prefix: str = "") -> list[tuple[str, str]]:
    """Extract normalized ``(METHOD, path)`` pairs from Starlette/FastAPI routes."""
    sigs: list[tuple[str, str]] = []
    _collect_route_signatures(routes, prefix=prefix, sigs=sigs)
    return sigs


def mount_analytic_routers(app: Any) -> list[str]:
    """Mount registered analytic-feed routers onto ``app`` idempotently and atomically.

    State is scoped strictly to ``app.state`` (never shared across separate
    ``FastAPI()`` instances). Validates ALL candidate routers and checks BOTH
    existing routes and inter-provider collisions BEFORE mutating ``app.routes``.
    """
    mounted: set[str] = set(getattr(app.state, _MOUNTED_STATE_ATTR, None) or ())
    existing_sigs = set(_route_signatures(getattr(app, "routes", ())))
    staged_sigs = set(existing_sigs)
    pending: list[tuple[str, str, Any]] = []

    for source_type, provider in list(_PROVIDERS.items()):
        router_factory = provider.get("router_factory")
        if router_factory is None:
            continue
        prefix = f"/v1/connectors/{source_type}"
        if prefix in mounted:
            continue
        router = router_factory()
        if router is None:
            continue

        candidate_sigs = _route_signatures(getattr(router, "routes", ()), prefix=prefix)
        seen_in_router: set[tuple[str, str]] = set()
        internal_dups: set[tuple[str, str]] = set()
        for sig in candidate_sigs:
            if sig in seen_in_router:
                internal_dups.add(sig)
            seen_in_router.add(sig)
        collisions = internal_dups | (staged_sigs & seen_in_router)
        if collisions:
            raise ValueError(
                f"duplicate (method, path) route collision mounting analytic "
                f"provider {source_type!r}: {sorted(collisions)}")
        staged_sigs |= seen_in_router
        pending.append((source_type, prefix, router))

    for source_type, prefix, router in pending:
        app.include_router(router, prefix=prefix)
        post_sigs = _route_signatures(getattr(app, "routes", ()))
        seen_post: set[tuple[str, str]] = set()
        post_dups: set[tuple[str, str]] = set()
        for sig in post_sigs:
            if sig in seen_post:
                post_dups.add(sig)
            seen_post.add(sig)
        if post_dups:
            raise ValueError(
                f"duplicate (method, path) route collision detected after "
                f"mounting analytic provider {source_type!r}: {sorted(post_dups)}")
        mounted.add(prefix)
        _logger.info("mounted analytic-feed router at %s", prefix)

    setattr(app.state, _MOUNTED_STATE_ATTR, mounted)
    return sorted(mounted)


def list_snapshot_runs(cp: Any, *, org_id: str, connector_id: str,
                       limit: int = 20) -> list[dict]:
    """Recent snapshot runs for one connector (staging is a read surface)."""
    return sc.snapshot_runs_list(cp, org_id=org_id, connector_id=connector_id,
                                 limit=limit)


# ── PII refusal (whole-batch payloads, coordinates, cursors) ────────────────

def _normalize_pii_key(key: Any) -> str:
    text = str(key).strip()
    text = _CAMEL_BOUNDARY_2.sub(r"\1_\2", text)
    text = _CAMEL_BOUNDARY_1.sub(r"\1_\2", text)
    text = _NON_ALNUM_SEP.sub("_", text)
    return re.sub(r"_+", "_", text).lower().strip("_")


def _as_row_record(row: SnapshotRowRecord | AnalyticSnapshotRow) -> SnapshotRowRecord:
    if isinstance(row, AnalyticSnapshotRow):
        return row.as_record()
    if isinstance(row, SnapshotRowRecord):
        return row
    raise TypeError(
        "a snapshot row must be SnapshotRowRecord or AnalyticSnapshotRow, got "
        f"{type(row).__name__}")


def _check_person_shaped_string(text: str, *, surface: str) -> None:
    """Refuse a string whose text or delimiter/whitespace segment looks like email/phone."""
    clean = str(text).strip()
    if not clean:
        return
    candidates = [clean]
    if _COORD_DELIM_RE.search(clean):
        candidates.extend(
            seg.strip() for seg in _COORD_DELIM_RE.split(clean) if seg.strip()
        )
    if any(ch.isspace() for ch in clean):
        for tok in clean.split():
            stripped = tok.strip(".,!?'\"<>()[]{}")
            if stripped:
                candidates.append(stripped)
            tok_stripped = tok.strip()
            if tok_stripped:
                candidates.append(tok_stripped)
    for cand in candidates:
        if _EMAIL_SHAPE.match(cand):
            raise PiiInSnapshotError(
                f"{surface} carries an EMAIL ADDRESS ({cand!r}) — staging and "
                "cursor surfaces are PII-minimized by design; use an opaque id instead")
    if _DATE_SHAPE.match(clean) or _UUID_SHAPE.match(clean) or _FLOAT_SHAPE.match(clean):
        return
    for cand in candidates:
        if _DATE_SHAPE.match(cand) or _UUID_SHAPE.match(cand) or _FLOAT_SHAPE.match(cand):
            continue
        if _PHONE_SHAPE.match(cand):
            digits = sum(1 for ch in cand if ch.isdigit())
            written = cand.startswith("+") or any(ch in cand for ch in " -()")
            if digits >= 7 and (written or digits >= 10):
                raise PiiInSnapshotError(
                    f"{surface} carries a PHONE NUMBER — staging and cursor "
                    "surfaces are PII-minimized by design; use an opaque id instead")


def _refuse_person_coordinate(coordinate: str) -> None:
    """Refuse a coordinate whose value (or segment) is an email or phone."""
    _check_person_shaped_string(
        str(coordinate),
        surface=f"snapshot row coordinate {coordinate!r}",
    )


def _refuse_forbidden_pii_tree(payload: Any, *, label: str) -> None:
    """Refuse forbidden raw-PII keys/values and non-JSON containers at any depth."""
    seen: set[int] = set()
    stack: list[tuple[object, int]] = [(payload, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > PAYLOAD_MAX_DEPTH:
            raise PiiInSnapshotError(
                f"{label} nests deeper than {PAYLOAD_MAX_DEPTH} levels — "
                "refused rather than stored unchecked")
        if not isinstance(node, _ALLOWED_PII_TREE_TYPES):
            raise PiiInSnapshotError(
                f"{label} contains unsupported non-JSON container/type "
                f"{type(node).__name__!r} — refused rather than inspected partially")
        if isinstance(node, (Mapping, list, tuple)):
            if id(node) in seen:
                continue
            seen.add(id(node))
        if isinstance(node, Mapping):
            for k, v in node.items():
                if isinstance(k, str):
                    _check_person_shaped_string(k, surface=f"{label} key")
                norm_k = _normalize_pii_key(k)
                if norm_k in FORBIDDEN_PII_KEYS:
                    raise PiiInSnapshotError(
                        f"{label} carries forbidden raw-PII key [{norm_k!r}] — "
                        "staging and cursor surfaces are PII-minimized by design; "
                        "store derived metrics, never raw PII")
                stack.append((v, depth + 1))
        elif isinstance(node, (list, tuple)):
            stack.extend((item, depth + 1) for item in node)
        elif isinstance(node, str):
            _check_person_shaped_string(node, surface=f"{label} string value")


def _refuse_forbidden_pii(payload: Any, *, coordinate: str) -> None:
    """Refuse raw PII in both the coordinate value and payload keys at any depth."""
    _refuse_person_coordinate(coordinate)
    _refuse_forbidden_pii_tree(payload, label=f"snapshot row {coordinate!r}")


def _refuse_pii_in_cursor(cursor: Mapping[str, Any] | None) -> None:
    """Refuse raw PII keys (or email/phone coordinate values) inside a cursor."""
    if cursor is None:
        return
    _refuse_forbidden_pii_tree(cursor, label="sync cursor")


def _coordinate_prop(external_coordinate: str | None) -> dict[str, str]:
    if not external_coordinate:
        return {}
    return {"externalCoordinate": str(external_coordinate)}


def _parse_instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _resolve_logical_source_key(
    cp: Any,
    *,
    org_id: str,
    connector_id: str | None,
    logical_source_key: str | None = None,
    connector_row: Mapping[str, Any] | None = None,
) -> str:
    """Resolve the canonical logical source key surviving connector reconnects."""
    if isinstance(logical_source_key, str) and logical_source_key.strip():
        return logical_source_key.strip()
    row = connector_row
    if row is None and connector_id:
        row = sc.connector_by_id(cp, org_id, connector_id)
    if row is not None:
        stored = row.get("logical_source_key")
        if isinstance(stored, str) and stored.strip():
            return stored.strip()
        stype = str(row.get("source_type") or "connector")
        cid = str(row.get("id") or connector_id or "")
        if cid:
            return f"{stype}:{cid}"
    if connector_id:
        return f"connector:{connector_id}"
    raise ValueError(
        "logical_source_key or an existing connector_id is required to resolve "
        "tombstone scope")


def is_coordinate_tombstoned(
    cp: Any,
    *,
    org_id: str,
    external_coordinate: str | None,
    connector_id: str | None = None,
    logical_source_key: str | None = None,
) -> bool:
    """Check durable erasure tombstones for ``external_coordinate``."""
    if not external_coordinate:
        return False
    return sc.erasure_tombstone_exists(
        cp,
        org_id=org_id,
        external_coordinate=str(external_coordinate),
        connector_id=connector_id,
        logical_source_key=logical_source_key,
    )


def assert_coordinate_admitted(
    cp: Any,
    *,
    org_id: str,
    external_coordinate: str | None,
    connector_id: str | None = None,
    logical_source_key: str | None = None,
) -> bool:
    """Admission-boundary tombstone check. Returns ``False`` when erased."""
    if not external_coordinate:
        return True
    _refuse_person_coordinate(str(external_coordinate))
    return not is_coordinate_tombstoned(
        cp,
        org_id=org_id,
        external_coordinate=str(external_coordinate),
        connector_id=connector_id,
        logical_source_key=logical_source_key,
    )


# ── store: staging + atomic fenced commit ───────────────────────────────────

class AnalyticFeedStore:
    """Staging persistence + atomic fenced cursor for one control plane."""

    def __init__(self, cp: Any) -> None:
        self.cp = cp

    def _current_connector(self, org_id: str, connector_id: str) -> dict | None:
        return sc.connector_by_id(self.cp, org_id, connector_id)

    def _current_generation(self, spec: SnapshotRunSpec) -> int | None:
        row = self._current_connector(spec.org_id, spec.connector_id)
        if row is None:
            return None
        generation = row.get("config_generation")
        return _require_exact_positive_int(generation, "config_generation") if generation is not None else None

    def _refuse_stale(self, *, org_id: str, connector_id: str,
                      expected: int | None, actual: int | None) -> None:
        if actual is None:
            raise StaleConfigGenerationError(
                f"connector {connector_id!r} in org {org_id!r} carries no "
                "config_generation, so a stale worker cannot be distinguished "
                "from a current one — refusing the write")
        actual_int = _require_exact_positive_int(actual, "actual_config_generation")
        if expected is not None:
            expected_int = _require_exact_positive_int(expected, "expected_config_generation")
            if expected_int != actual_int:
                raise StaleConfigGenerationError(
                    f"connector {connector_id!r} in org {org_id!r} is at "
                    f"config_generation {actual_int}, but this worker started at "
                    f"{expected_int} — refusing the write so a stale pass cannot "
                    "advance the cursor over a newer configuration")

    def begin_run(self, spec: SnapshotRunSpec) -> str:
        """Verify the fence and cursor PII rules, then record a ``running`` run."""
        _refuse_pii_in_cursor(spec.watermark_cursor_snapshot)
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

    def write_rows(
        self,
        run_id: str,
        org_id: str,
        connector_id: str,
        provider: str,
        rows: Iterable[SnapshotRowRecord | AnalyticSnapshotRow],
        *,
        logical_source_key: str | None = None,
    ) -> int:
        """Whole-batch PII validation, then stage non-tombstoned rows.

        Every non-tombstoned row in the batch is validated for forbidden PII
        keys and person-shaped coordinates BEFORE the first insert, so a batch
        carrying any PII fails closed with zero rows staged. Tombstones are
        consulted by ``logical_source_key`` (and re-checked per row before
        insert) so concurrent erasure and disconnect/reconnect both stay
        non-resurrecting.
        """
        records = [_as_row_record(raw) for raw in rows]
        effective_key = _resolve_logical_source_key(
            self.cp,
            org_id=org_id,
            connector_id=connector_id,
            logical_source_key=logical_source_key,
        )
        tombstones = {
            row["external_coordinate"]
            for row in sc.erasure_tombstones_for_connector(
                self.cp,
                org_id=org_id,
                connector_id=connector_id,
                logical_source_key=effective_key,
            )
            if row.get("external_coordinate")
        }

        # Whole-batch PII refusal BEFORE tombstone filtering so PII rows cannot
        # slip through just because a coordinate happened to be tombstoned.
        for row in records:
            _refuse_forbidden_pii(
                row.normalized_payload,
                coordinate=row.external_coordinate,
            )

        admitted: list[SnapshotRowRecord] = [
            row for row in records
            if row.external_coordinate not in tombstones
        ]

        written = 0
        for row in admitted:
            # Re-check tombstone right before staging insert to close concurrent
            # erasure races.
            if is_coordinate_tombstoned(
                self.cp,
                org_id=org_id,
                external_coordinate=row.external_coordinate,
                connector_id=connector_id,
                logical_source_key=effective_key,
            ):
                continue
            try:
                inserted = sc.snapshot_row_insert(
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
            except Exception as exc:
                msg = str(exc)
                if "erased_coordinate_tombstoned" in msg or getattr(exc, "pg_code", None) == "P0001":
                    continue
                raise
            if not inserted or not inserted.get("row_id"):
                raise RuntimeError(
                    f"failed to stage snapshot row {row.external_coordinate!r} "
                    f"for run {run_id!r}")
            written += 1
        return written

    def commit_run(
        self,
        run_id: str,
        *,
        org_id: str,
        connector_id: str,
        expected_config_generation: int | None,
        new_cursor: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Atomically commit ``run_id`` and advance cursor through contiguous prefix.

        Delegates to ``public.complete_connector_snapshot_run`` RPC so
        ``config_generation`` fencing and contiguous prefix verification run
        atomically under a row lock.
        """
        if expected_config_generation is None:
            raise StaleConfigGenerationError(
                f"refusing to commit run {run_id!r} for connector "
                f"{connector_id!r} in org {org_id!r} — no config_generation "
                "was supplied")
        expected_config_generation = _require_exact_positive_int(
            expected_config_generation, "expected_config_generation"
        )
        _refuse_pii_in_cursor(new_cursor)
        result = sc.snapshot_run_complete(
            self.cp,
            run_id=run_id,
            org_id=org_id,
            connector_id=connector_id,
            expected_config_generation=expected_config_generation,
            new_cursor=dict(new_cursor) if new_cursor is not None else None,
        )
        reason = result.get("reason")
        if reason == "stale_config_generation":
            raise StaleConfigGenerationError(
                f"connector {connector_id!r} in org {org_id!r} moved to "
                f"config_generation {result.get('actual_config_generation')} "
                f"(expected {expected_config_generation}) — refusing commit")
        if not result.get("committed"):
            raise RuntimeError(
                f"failed to commit snapshot run {run_id!r} for connector "
                f"{connector_id!r}: {reason or result}")
        return dict(result)

    def fail_run(
        self,
        run_id: str,
        *,
        org_id: str,
        connector_id: str,
        error_msg: str,
        expected_config_generation: int | None = None,
    ) -> dict[str, Any]:
        """Atomically mark ``run_id`` failed via SQL RPC without clobbering newer commits."""
        if expected_config_generation is None:
            row = self._current_connector(org_id, connector_id)
            if row is not None and row.get("config_generation") is not None:
                expected_config_generation = _require_exact_positive_int(
                    row["config_generation"], "config_generation"
                )
        if expected_config_generation is None:
            raise StaleConfigGenerationError(
                f"refusing fail_run for {connector_id!r} in org {org_id!r} "
                "without config_generation")
        expected_config_generation = _require_exact_positive_int(
            expected_config_generation, "expected_config_generation"
        )
        result = sc.snapshot_run_fail(
            self.cp,
            run_id=run_id,
            org_id=org_id,
            connector_id=connector_id,
            expected_config_generation=expected_config_generation,
            error=error_msg,
        )
        reason = result.get("reason")
        if reason == "stale_config_generation":
            raise StaleConfigGenerationError(
                f"connector {connector_id!r} in org {org_id!r} moved to "
                f"config_generation {result.get('actual_config_generation')} "
                f"(expected {expected_config_generation}) — refusing fail_run")
        if not result.get("failed") and reason not in ("invalid_run_status",):
            raise RuntimeError(
                f"failed to mark snapshot run {run_id!r} as failed in org "
                f"{org_id!r}: {reason or result}")
        return dict(result)


# ── checked write outcomes & reading projection ─────────────────────────────

def _assert_write_landed(
    write_sink: Sequence[Any],
    record_sink: Sequence[Any],
    *,
    entity_id: str,
    operation: str,
    require_non_empty: bool = False,
) -> None:
    """Raise :class:`IncompleteFeedProjectionError` on any refused/deferred write.

    Catches:
    - ``RecordWriteOutcome.REFUSED`` (even when ``appended=True`` in dual mode);
    - ``LiveWrite.deferred=True`` or ``LiveWrite.unprojected > 0``;
    - ``appended=False and applied=False`` (record-only refusal or append failure);
    - any explicit ``LiveWrite.refusal`` (e.g. ``projection_raised``, ``append_failed``);
    - empty ``write_sink`` and ``record_sink`` when a journal/record store is active.
    """
    seen_write = False
    for lw in write_sink:
        if lw is None:
            continue
        seen_write = True
        rec = getattr(lw, "record", None)
        appended = bool(getattr(lw, "appended", False))
        applied = bool(getattr(lw, "applied", False))
        deferred = bool(getattr(lw, "deferred", False))
        unprojected = int(getattr(lw, "unprojected", 0) or 0)
        refusal = getattr(lw, "refusal", None)

        if deferred:
            raise IncompleteFeedProjectionError(
                f"{operation} for {entity_id!r} was deferred without landing "
                f"(deferred=True, unprojected={unprojected})",
                operation=operation,
                target_id=entity_id,
                reason="deferred",
            )
        if unprojected > 0:
            raise IncompleteFeedProjectionError(
                f"{operation} for {entity_id!r} left {unprojected} unprojected "
                "event(s) instead of landing durably",
                operation=operation,
                target_id=entity_id,
                reason="unprojected",
            )
        if rec is not None:
            outcome = getattr(rec, "outcome", None)
            if outcome == RecordWriteOutcome.REFUSED:
                rec_refusal = getattr(rec, "refusal", None) or refusal or "refused"
                raise IncompleteFeedProjectionError(
                    f"{operation} for {entity_id!r} did not land in the durable "
                    f"record (outcome=REFUSED, refusal={rec_refusal!r}, "
                    f"appended={appended}, applied={applied})",
                    operation=operation,
                    target_id=entity_id,
                    reason=str(rec_refusal),
                )
            if outcome != RecordWriteOutcome.NOT_ARMED and not applied:
                raise IncompleteFeedProjectionError(
                    f"{operation} for {entity_id!r} was not applied to the "
                    f"durable record (outcome={outcome!r}, appended={appended})",
                    operation=operation,
                    target_id=entity_id,
                    reason="not_applied",
                )
        if refusal:
            raise IncompleteFeedProjectionError(
                f"{operation} for {entity_id!r} reported write refusal "
                f"{refusal!r} (appended={appended}, applied={applied})",
                operation=operation,
                target_id=entity_id,
                reason=str(refusal),
            )
        if not appended and not applied:
            raise IncompleteFeedProjectionError(
                f"{operation} for {entity_id!r} landed in neither journal nor "
                "durable record (appended=False, applied=False)",
                operation=operation,
                target_id=entity_id,
                reason="not_landed",
            )

    seen_record = False
    for rw in record_sink:
        if rw is None:
            continue
        seen_record = True
        outcome = getattr(rw, "outcome", None)
        if outcome == RecordWriteOutcome.REFUSED:
            rec_refusal = getattr(rw, "refusal", None) or "refused"
            raise IncompleteFeedProjectionError(
                f"{operation} for {entity_id!r} did not land in the durable "
                f"record (outcome=REFUSED, refusal={rec_refusal!r})",
                operation=operation,
                target_id=entity_id,
                reason=str(rec_refusal),
            )
        if (
            outcome is not None
            and outcome != RecordWriteOutcome.NOT_ARMED
            and getattr(rw, "applied", True) is False
        ):
            raise IncompleteFeedProjectionError(
                f"{operation} for {entity_id!r} was left unapplied in the "
                f"durable record (outcome={outcome!r})",
                operation=operation,
                target_id=entity_id,
                reason="not_applied",
            )

    if require_non_empty and not seen_write and not seen_record:
        raise IncompleteFeedProjectionError(
            f"{operation} for {entity_id!r} emitted no durable write outcome "
            "(empty write_sink and record_sink while journal/record is active)",
            operation=operation,
            target_id=entity_id,
            reason="empty_sinks",
        )


def _find_live_event_by_origin_key(sdk: Any, origin_key: str) -> str | None:
    """The newest LIVE ``:Event`` carrying ``originKey == origin_key``, or ``None``."""
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.originKey = $value "
        f"AND {_cypher_event_not_terminal('e')} "
        "AND (e.supersededBy IS NULL OR e.supersededBy = '') "
        "RETURN e.id ORDER BY id(e) DESC LIMIT 1",
        params={"value": origin_key},
    ).result_set
    return str(rows[0][0]) if rows and rows[0] and rows[0][0] else None


def _require_registered_source_kind(source_kind: str) -> None:
    """Refuse an unregistered ``source_kind`` BEFORE any durable write."""
    if source_kind not in _SOURCE_KINDS:
        raise ValueError(
            f"source_kind {source_kind!r} is not registered in "
            "source_credibility.SOURCE_KIND_DEFAULTS — register it (neutral "
            "`None` for a machine feed) before projecting readings")


def _has_durable_store(sdk: Any) -> bool:
    has_log = callable(getattr(sdk, "_get_event_log", None)) and sdk._get_event_log() is not None
    has_rec = callable(getattr(sdk, "_pg_record_scope", None)) and sdk._pg_record_scope() is not None
    return bool(has_log or has_rec)


def _indicator_object_id(slug: str) -> str:
    """Deterministic Object ID for analytic indicator creation retries."""
    digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:32]
    return f"ind:{digest}"


def _strict_write_scope(ws: list[Any], rs: list[Any]):
    """Enter the SDK's strict-durable ContextVar outcome scope for a write."""
    from tortoise.sdk import _write_outcome_scope

    return _write_outcome_scope(ws, rs, strict_durable=True)


def _ensure_indicator(sdk: Any, spec: ReadingSpec) -> str:
    """Resolve a live indicator Object by slug, creating it durably on first use."""
    rows = sdk._get_proj().g.ro_query(
        "MATCH (o:Object) WHERE o.objectKind = 'indicator' AND o.slug = $slug "
        f"AND {_terminal_excluded('o.status')} "
        "RETURN o.id LIMIT 1",
        params={"slug": spec.indicator_slug},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    ws: list[Any] = []
    rs: list[Any] = []
    with _strict_write_scope(ws, rs):
        created = sdk._create_object(
            spec.indicator_name,
            objectKind="indicator",
            slug=spec.indicator_slug,
            _server_id=_indicator_object_id(spec.indicator_slug),
        )
    indicator_id = created.get("id")
    if not indicator_id:
        raise IncompleteFeedProjectionError(
            f"failed to mint indicator {spec.indicator_slug!r}")
    _assert_write_landed(
        ws, rs, entity_id=str(indicator_id), operation="create_indicator",
        require_non_empty=_has_durable_store(sdk))
    return str(indicator_id)


def _wire_source_node(sdk: Any, *, source_url: str, source_kind: str) -> None:
    """Upsert the ``:Source`` durably and verify its record write landed."""
    proj = sdk._get_proj()
    existed_before = bool(proj._resolve_entity(source_url, by_id=True, by_url=True))
    if not existed_before and callable(getattr(sdk, "_lookup_source_by_url_in_record", None)):
        existed_before = bool(sdk._lookup_source_by_url_in_record(source_url))
    ws: list[Any] = []
    rs: list[Any] = []
    with _strict_write_scope(ws, rs):
        sdk._create_source(source_url, source_kind)
    _assert_write_landed(
        ws, rs, entity_id=source_url, operation="create_source",
        require_non_empty=(not existed_before and _has_durable_store(sdk)))


def _origin_reading_event_id(origin_key: str) -> str:
    """Deterministic Event ID for :func:`project_indicator_reading` retries."""
    digest = hashlib.sha256(origin_key.encode("utf-8")).hexdigest()[:32]
    return f"reading:{digest}:rev1"


def _has_source_references_edge(
    sdk: Any,
    *,
    source_url: str,
    event_id: str,
) -> bool:
    """Return True iff ``(Source)-[:references]->(Event)`` exists in FalkorDB."""
    g = sdk._get_proj().g
    rows = g.ro_query(
        "MATCH (s:Source)-[:references]->(e:Event) "
        "WHERE e.id = $eid AND (s.url = $url OR s.canonicalUrl = $url) "
        "RETURN count(e) LIMIT 1",
        params={"eid": event_id, "url": source_url},
    ).result_set
    linked = int(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else 0
    if linked < 1:
        rows_any = g.ro_query(
            "MATCH (s:Source)-[:references]->(e:Event) "
            "WHERE e.id = $eid RETURN count(s) LIMIT 1",
            params={"eid": event_id},
        ).result_set
        linked = (
            int(rows_any[0][0])
            if rows_any and rows_any[0] and rows_any[0][0] is not None
            else 0
        )
    return linked >= 1


def _has_about_object_edge(
    sdk: Any,
    *,
    event_id: str,
    indicator_id: str | None = None,
) -> bool:
    """Return True iff ``(Event)-[:aboutObject]->(Object)`` exists in FalkorDB."""
    g = sdk._get_proj().g
    if indicator_id:
        about_rows = g.ro_query(
            "MATCH (e:Event)-[:aboutObject]->(o:Object) "
            "WHERE e.id = $eid AND o.id = $iid RETURN count(o) LIMIT 1",
            params={"eid": event_id, "iid": indicator_id},
        ).result_set
    else:
        about_rows = g.ro_query(
            "MATCH (e:Event)-[:aboutObject]->(o:Object) "
            "WHERE e.id = $eid RETURN count(o) LIMIT 1",
            params={"eid": event_id},
        ).result_set
    about_cnt = (
        int(about_rows[0][0])
        if about_rows and about_rows[0] and about_rows[0][0] is not None
        else 0
    )
    return about_cnt >= 1


def _repair_about_object_edge(
    sdk: Any,
    *,
    event_id: str,
    indicator_id: str,
) -> None:
    """Durably emit ``DirectEdgeCreated`` and apply ``aboutObject`` to FalkorDB."""
    from tortoise.live import reading_event_lock_for
    from tortoise.projection import _live_write_scope

    edge_ws: list[Any] = []
    edge_rs: list[Any] = []
    edge_ok = sdk._emit_event(
        "DirectEdgeCreated",
        id=f"{event_id}->{indicator_id}:aboutObject",
        src=event_id,
        tgt=indicator_id,
        edge_type="aboutObject",
        source_label="Event",
        target_label="Object",
        write_sink=edge_ws,
        record_sink=edge_rs,
    )
    sdk._verify_strict_durable_outcome(
        "about_edge:aboutObject",
        f"{event_id}->{indicator_id}",
        edge_ws,
        edge_rs,
        emitted=edge_ok,
    )
    proj = sdk._get_proj()
    with reading_event_lock_for(event_id), _live_write_scope("create_entity"):
        proj.create_about_edge(
            event_id,
            indicator_id,
            "aboutObject",
            target_label="Object",
            emit_record=False,
        )


def _verify_reading_edges(
    sdk: Any,
    *,
    source_url: str,
    event_id: str,
    indicator_id: str | None = None,
) -> None:
    """Verify both durable edges ``(Source)-[:references]->(Event)`` and ``(Event)-[:aboutObject]->(Object)``."""
    if not _has_source_references_edge(sdk, source_url=source_url, event_id=event_id):
        raise IncompleteFeedProjectionError(
            f"provenance edge (Source {source_url!r})-[:references]->(Event "
            f"{event_id!r}) did not land",
            operation="verify_source_references_edge",
            target_id=event_id,
            reason="missing_references_edge",
        )
    if not _has_about_object_edge(sdk, event_id=event_id, indicator_id=indicator_id):
        raise IncompleteFeedProjectionError(
            f"aboutObject edge (Event {event_id!r})-[:aboutObject]->"
            f"(Object {indicator_id or '?'!r}) did not land",
            operation="verify_about_object_edge",
            target_id=event_id,
            reason="missing_about_object_edge",
        )


def _compensate_tombstoned_event(sdk: Any, event_id: str) -> dict[str, Any]:
    """Delete an Event if a concurrent R5 tombstone landed before return."""
    ws: list[Any] = []
    rs: list[Any] = []
    with _strict_write_scope(ws, rs):
        sdk._delete_entity(event_id)
    _assert_write_landed(
        ws, rs, entity_id=event_id, operation="compensate_tombstoned_event")
    return {
        "erased": True,
        "tombstoned": True,
        "created": False,
        "event_id": None,
        "indicator_id": None,
    }


def _project_spec_reading_event(
    sdk: Any,
    spec: ReadingSpec,
    *,
    indicator_id: str,
    event_id: str,
    connector_id: str | None,
    logical_source_key: str | None,
    org_id: str | None,
    operation: str,
) -> str:
    """Upsert Source + Event durably with deterministic ``_server_id``."""
    _wire_source_node(sdk, source_url=spec.source_url, source_kind=spec.source_kind)

    extra_scope: dict[str, Any] = {}
    if connector_id or spec.connector_id:
        extra_scope["connectorId"] = str(connector_id or spec.connector_id)
    if logical_source_key or spec.logical_source_key:
        extra_scope["logicalSourceKey"] = str(
            logical_source_key or spec.logical_source_key)
    if org_id:
        extra_scope["orgId"] = str(org_id)

    ws: list[Any] = []
    rs: list[Any] = []
    with _strict_write_scope(ws, rs), getattr(
            sdk, "_connector_ownership_write_scope", contextlib.nullcontext)():
        event = sdk._create_event(
            f"{spec.indicator_slug} reading",
            "measurement",
            _server_id=event_id,
            aboutObject=indicator_id,
            startedAt=spec.started_at,
            periodStart=spec.period_start,
            periodEnd=spec.period_end,
            definitionVersion=spec.definition_version,
            originKey=spec.origin_key,
            admissionScope=spec.admission_scope,
            sourceUrl=spec.source_url,
            sourceKind=spec.source_kind,
            **_coordinate_prop(spec.external_coordinate),
            **extra_scope,
            **dict(spec.value_props),
        )
    created_id = event.get("id") or event.get("eventId")
    if not created_id:
        raise IncompleteFeedProjectionError(
            f"failed to mint a reading Event for {spec.indicator_slug!r}")
    created_id = str(created_id)
    _assert_write_landed(
        ws, rs, entity_id=created_id, operation=operation,
        require_non_empty=_has_durable_store(sdk))
    return created_id


def project_indicator_reading(
    sdk: Any,
    spec: ReadingSpec,
    *,
    cp: Any = None,
    org_id: str | None = None,
    connector_id: str | None = None,
    logical_source_key: str | None = None,
) -> dict[str, Any]:
    """Project ONE single-value reading as an ``:Event``, idempotently.

    Returns ``{"created": bool, "event_id": str | None, "indicator_id": str | None}``
    (with ``tombstoned=True`` when refused at the erasure boundary).
    """
    _validate_reading_value_props(spec.value_props)
    _require_registered_source_kind(spec.source_kind)
    if spec.external_coordinate:
        _refuse_person_coordinate(spec.external_coordinate)
        if (
            cp is not None
            and org_id
            and is_coordinate_tombstoned(
                cp,
                org_id=org_id,
                external_coordinate=spec.external_coordinate,
                connector_id=connector_id or spec.connector_id,
                logical_source_key=logical_source_key or spec.logical_source_key,
            )
        ):
            return {
                "created": False,
                "tombstoned": True,
                "event_id": None,
                "indicator_id": None,
            }

    indicator_id = _ensure_indicator(sdk, spec)
    existing = _find_live_event_by_origin_key(sdk, spec.origin_key)
    if existing is not None:
        has_ref = _has_source_references_edge(
            sdk, source_url=spec.source_url, event_id=existing)
        has_about = _has_about_object_edge(
            sdk, event_id=existing, indicator_id=indicator_id)
        if not has_ref:
            _project_spec_reading_event(
                sdk, spec,
                indicator_id=indicator_id,
                event_id=existing,
                connector_id=connector_id,
                logical_source_key=logical_source_key,
                org_id=org_id,
                operation="repair_reading_event",
            )
        elif not has_about:
            _repair_about_object_edge(
                sdk, event_id=existing, indicator_id=indicator_id)
        _verify_reading_edges(
            sdk, source_url=spec.source_url, event_id=existing,
            indicator_id=indicator_id)
        return {
            "created": False,
            "event_id": existing,
            "indicator_id": indicator_id,
        }

    # Upsert Source first so a Source write failure never leaves an orphan Event.
    event_id = _project_spec_reading_event(
        sdk, spec,
        indicator_id=indicator_id,
        event_id=_origin_reading_event_id(spec.origin_key),
        connector_id=connector_id,
        logical_source_key=logical_source_key,
        org_id=org_id,
        operation="create_reading_event",
    )
    if (
        spec.external_coordinate
        and cp is not None
        and org_id
        and is_coordinate_tombstoned(
            cp,
            org_id=org_id,
            external_coordinate=spec.external_coordinate,
            connector_id=connector_id or spec.connector_id,
            logical_source_key=logical_source_key or spec.logical_source_key,
        )
    ):
        return _compensate_tombstoned_event(sdk, event_id)
    _verify_reading_edges(
        sdk, source_url=spec.source_url, event_id=event_id,
        indicator_id=indicator_id)
    return {
        "created": True,
        "event_id": event_id,
        "indicator_id": indicator_id,
    }


# ── provider-agnostic canonical binding contract (#17489) ───────────────────


def canonical_sync_fields(
    system: str,
    official_state: Mapping[str, Any] | None = None,
    fields: Iterable[Any] | None = None,
) -> list[dict[str, Any]]:
    """Normalize an adapter's synced fields, deriving immutable field IDs from
    ``<system>.<canonical_property>`` when the adapter only supplies an
    ``official_state`` mapping. Provider adapters SHOULD pass explicit upstream
    field IDs so display-label renames keep syncing."""
    if isinstance(official_state, str):
        # A scalar Official State (e.g. "Negotiation") binds to status.
        official_state = {"status": official_state.strip()}
    out: list[dict[str, Any]] = []
    if fields:
        for raw in fields:
            if isinstance(raw, Mapping):
                entry = dict(raw)
            else:
                entry = {
                    "field_id": getattr(raw, "field_id", None),
                    "label": getattr(raw, "label", None),
                    "value": getattr(raw, "value", None),
                    "value_type": getattr(raw, "value_type", None),
                    "canonical_property": getattr(raw, "canonical_property", None),
                }
            raw_field_id = (
                entry.get("field_id")
                or entry.get("fieldId")
                or entry.get("id")
                or entry.get("key")
            )
            if raw_field_id:
                entry["field_id"] = str(raw_field_id).strip()
            else:
                prop = entry.get("canonical_property") or entry.get("label") or "field"
                entry["field_id"] = f"{str(system).strip().lower()}.{prop}"
            if (
                entry.get("value_type") is None
                and not entry.get("type")
                and not entry.get("valueType")
            ):
                value = entry.get("value")
                if isinstance(value, bool):
                    entry["value_type"] = "boolean"
                elif isinstance(value, (int, float)):
                    entry["value_type"] = "number"
                elif isinstance(value, str):
                    entry["value_type"] = "string"
                elif isinstance(value, (list, tuple)):
                    entry["value_type"] = "list"
                elif isinstance(value, Mapping):
                    entry["value_type"] = "object"
            out.append(entry)
        return out
    for key, value in (official_state if isinstance(official_state, Mapping) else {}).items():
        if isinstance(value, bool):
            value_type = "boolean"
        elif isinstance(value, (int, float)):
            value_type = "number"
        elif isinstance(value, str):
            value_type = "string"
        elif isinstance(value, (list, tuple)):
            value_type = "list"
        elif isinstance(value, Mapping):
            value_type = "object"
        else:
            value_type = None
        out.append({
            "field_id": f"{str(system).strip().lower()}.{key}",
            "label": str(key),
            "value": value,
            "value_type": value_type,
            "canonical_property": str(key),
        })
    return out


def canonical_sync_props(
    *,
    canonical_system: str,
    external_id: str,
    official_state: Mapping[str, Any] | None = None,
    fields: Iterable[Any] | None = None,
    previous_props: Mapping[str, Any] | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Build graph-ready canonical binding props without writing."""
    from tortoise.canonical_schema import build_canonical_props

    resolved_fields = canonical_sync_fields(canonical_system, official_state, fields)
    return build_canonical_props(
        previous_props,
        resolved_fields,
        system=canonical_system,
        external_id=external_id,
        synced_at=synced_at,
        official_state=official_state,
    )


def stamp_canonical_record(
    sdk: Any,
    entity_id: str,
    *,
    canonical_system: str,
    external_id: str,
    official_state: Mapping[str, Any] | None = None,
    fields: Iterable[Any] | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """Persist canonical binding props + schema-drift health cards onto an entity.

    Hosted commercial/CRM adapters call this from their sync path; the OSS
    core stays provider-agnostic (no provider-specific code or names).
    """
    from tortoise.canonical_schema import apply_canonical_sync

    resolved_fields = canonical_sync_fields(canonical_system, official_state, fields)
    return apply_canonical_sync(
        sdk,
        entity_id,
        resolved_fields,
        system=canonical_system,
        external_id=external_id,
        synced_at=synced_at,
        official_state=official_state,
    )


# ── bound-instance connector contract ───────────────────────────────────────

class AnalyticFeedConnector:
    """Provider-agnostic half of one analytic connector instance."""

    source_type: str = ""
    default_admission_scope: str = "org:default"
    canonical_system: str = ""

    def __init__(
        self,
        *,
        cp: Any,
        sdk: Any,
        org_id: str,
        connector_id: str,
        expected_generation: int | None = None,
        logical_source_key: str | None = None,
    ) -> None:
        self.cp = cp
        self.sdk = sdk
        self.org_id = org_id
        self.connector_id = connector_id
        if expected_generation is not None:
            _require_exact_positive_int(expected_generation, "expected_generation")
        self.expected_generation = expected_generation
        self._logical_source_key = logical_source_key
        self._store = AnalyticFeedStore(cp)

    def stamp_canonical_state(
        self,
        entity_id: str,
        *,
        external_id: str,
        official_state: Mapping[str, Any] | None = None,
        fields: Iterable[Any] | None = None,
        synced_at: str | None = None,
        canonical_system: str | None = None,
    ) -> dict[str, Any]:
        """Provider-agnostic hook for adapters to stamp ``canonicalSystem`` /
        ``officialState`` / ``lastSyncedAt`` / per-property authority / Drift
        Health Cards onto a synced entity (#17489)."""
        system = canonical_system or self.canonical_system or self.source_type
        if not system:
            raise ValueError("canonical_system is required to stamp canonical state")
        return stamp_canonical_record(
            self.sdk,
            entity_id,
            canonical_system=system,
            external_id=external_id,
            official_state=official_state,
            fields=fields,
            synced_at=synced_at,
        )

    @property
    def logical_source_key(self) -> str:
        return _resolve_logical_source_key(
            self.cp,
            org_id=self.org_id,
            connector_id=self.connector_id,
            logical_source_key=self._logical_source_key,
        )

    def load_connector_with_secret(self) -> dict:
        """Read the connector row INCLUDING ``credential_enc`` (still encrypted)."""
        row = sc.connector_by_id_with_secret(
            self.cp, self.org_id, self.connector_id)
        if row is None:
            raise LookupError(
                f"connector {self.connector_id!r} not found in org "
                f"{self.org_id!r}")
        return row

    def assert_generation_current(self) -> None:
        """Refresh the fence from the control plane and refuse if it moved."""
        if self.expected_generation is not None:
            _require_exact_positive_int(self.expected_generation, "expected_generation")
        row = sc.connector_by_id(self.cp, self.org_id, self.connector_id)
        actual = None
        if row is not None and row.get("config_generation") is not None:
            actual = _require_exact_positive_int(row["config_generation"], "config_generation")
        self._store._refuse_stale(
            org_id=self.org_id,
            connector_id=self.connector_id,
            expected=self.expected_generation,
            actual=actual,
        )
        if self.expected_generation is None:
            self.expected_generation = actual

    def _generation(self) -> int:
        self.assert_generation_current()
        if self.expected_generation is None:
            raise StaleConfigGenerationError(
                f"connector {self.connector_id!r} in org {self.org_id!r} "
                "carries no config_generation — refusing to write")
        return _require_exact_positive_int(self.expected_generation, "expected_generation")

    def admit_coordinate(self, external_coordinate: str) -> bool:
        """Check coordinate PII shape and durable tombstones at admission."""
        return assert_coordinate_admitted(
            self.cp,
            org_id=self.org_id,
            external_coordinate=external_coordinate,
            connector_id=self.connector_id,
            logical_source_key=self.logical_source_key,
        )

    # -- snapshot lifecycle ---------------------------------------------

    def begin_snapshot_run(
        self,
        *,
        provider: str,
        period_start: str,
        period_end: str,
        observed_at: str,
        definition_version: str = "v1",
        payload_hash: str = "",
        watermark_cursor_snapshot: dict | None = None,
    ) -> dict[str, Any]:
        """Open a snapshot run; returns ``{"run_id", "config_generation"}``."""
        if not payload_hash:
            raise ValueError(
                "begin_snapshot_run needs a non-empty payload_hash")
        generation = self._generation()
        connector = sc.connector_by_id(self.cp, self.org_id, self.connector_id)
        if connector is None:
            raise LookupError(
                f"connector {self.connector_id!r} not found in org "
                f"{self.org_id!r}")
        graph_id = connector.get("graph_id")
        if not graph_id:
            raise RuntimeError(
                f"connector {self.connector_id!r} in org {self.org_id!r} "
                "carries no graph_id — refusing to open snapshot run")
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
        self,
        *,
        run_id: str,
        rows: Sequence[SnapshotRowRecord | AnalyticSnapshotRow],
        provider: str | None = None,
    ) -> int:
        """Stage rows for ``run_id`` (whole-batch PII refusal + tombstone filter)."""
        self._generation()
        effective_provider = _validate_provider_slug(
            provider if provider is not None else self.source_type
        )
        return self._store.write_rows(
            run_id,
            self.org_id,
            self.connector_id,
            effective_provider,
            rows,
            logical_source_key=self.logical_source_key,
        )

    def complete_snapshot_run(
        self,
        *,
        run_id: str,
        sync_cursor: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Atomically commit ``run_id`` and advance cursor through contiguous prefix."""
        generation = self._generation()
        return self._store.commit_run(
            run_id,
            org_id=self.org_id,
            connector_id=self.connector_id,
            expected_config_generation=generation,
            new_cursor=sync_cursor,
        )

    def fail_snapshot_run(self, *, run_id: str, error: str) -> dict[str, Any]:
        """Atomically mark the run failed; never clobber newer completion."""
        return self._store.fail_run(
            run_id,
            org_id=self.org_id,
            connector_id=self.connector_id,
            error_msg=error,
            expected_config_generation=self.expected_generation,
        )

    # -- reading lifecycle ----------------------------------------------

    def find_live_reading_for_key(self, snapshot_key: SnapshotKey) -> dict | None:
        """The live reading Event for a snapshot coordinate, or ``None``."""
        if not snapshot_key.logical_source_key:
            snapshot_key = replace(
                snapshot_key, logical_source_key=self.logical_source_key)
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
                if k in (
                    QUANTITY_MINOR, QUANTITY_EXPONENT, "unit",
                    "amountMinor", "currency", "minorUnitExponent",
                    "basisPoints", "value",
                )
            },
        }

    def _before_reconcile_chain(self, coordinate: str) -> None:
        """Hook invoked before mutating live reading chains during reconciliation."""
        del coordinate

    def _before_create_reading_event(
        self,
        *,
        reading: AnalyticReading,
        snapshot_run_id: str,
        revision: int,
        supersedes_event_id: str | None,
    ) -> None:
        """Hook invoked immediately before creating a reading Event (after Source upsert)."""
        del reading, snapshot_run_id, revision, supersedes_event_id

    def _after_create_reading_event(
        self,
        *,
        event_id: str,
        reading: AnalyticReading,
        snapshot_run_id: str,
        revision: int,
        supersedes_event_id: str | None,
    ) -> None:
        """Hook invoked immediately after creating a reading Event; raise to compensate."""
        del event_id, reading, snapshot_run_id, revision, supersedes_event_id

    def _fencing_revision_for_run(self, snapshot_run_id: str) -> int:
        return _parse_run_source_revision(snapshot_run_id)

    def _active_write_fence(self) -> Callable[[], None] | None:
        return None

    def _retire_stale_orphan_reading(self, orphan_event_id: str, *, reason: str) -> None:
        ws: list[Any] = []
        rs: list[Any] = []
        with _strict_write_scope(ws, rs):
            self.sdk.update_knowledge(
                orphan_event_id,
                status="retracted",
                retractedReason=reason,
            )
        _assert_write_landed(
            ws,
            rs,
            entity_id=orphan_event_id,
            operation="retire_stale_orphan_reading",
            require_non_empty=_has_durable_store(self.sdk),
        )

    def _fenced_update_event(
        self,
        event_id: str,
        *,
        coordinate: str,
        fencing_rev: int,
        fencing_mode: str = "strict_lt",
        successor_id: str | None = None,
        expected_snapshot_run_id: str | None = None,
        use_active_fence: bool = True,
        operation: str,
        props: Mapping[str, Any],
    ) -> None:
        if not hasattr(self.sdk, "_fenced_update_event"):
            raise RuntimeError("sdk lacks _fenced_update_event for fenced analytic write")
        extra_kw: dict[str, Any] = {}
        if expected_snapshot_run_id is not None:
            extra_kw["expected_snapshot_run_id"] = expected_snapshot_run_id
        ws: list[Any] = []
        rs: list[Any] = []
        with _strict_write_scope(ws, rs):
            self.sdk._fenced_update_event(
                event_id,
                fencing_coordinate=coordinate,
                fencing_revision=fencing_rev,
                fencing_mode=fencing_mode,
                successor_id=successor_id,
                fencing_check=self._active_write_fence() if use_active_fence else None,
                **extra_kw,
                **dict(props),
            )
        _assert_write_landed(
            ws,
            rs,
            entity_id=event_id,
            operation=operation,
            require_non_empty=_has_durable_store(self.sdk),
        )

    def _live_reading_props(
        self, coordinate: str, *, reconcile_chain: bool = False,
    ) -> dict | None:
        rows = self.sdk._get_proj().g.ro_query(
            "MATCH (e:Event) WHERE e.snapshotCoordinate = $coord "
            f"AND {_cypher_event_not_terminal('e')} "
            "AND (e.supersededBy IS NULL OR e.supersededBy = '') "
            "RETURN properties(e) ORDER BY id(e) DESC LIMIT 10",
            params={"coord": coordinate},
        ).result_set
        live_list = [dict(r[0]) for r in rows if r and isinstance(r[0], Mapping)]
        all_by_id: dict[str, dict] = {}
        if hasattr(self.sdk, "_analytic_coord_events_snapshot"):
            snap_events = list(self.sdk._analytic_coord_events_snapshot(coordinate))
            by_id_live = {
                str(p.get("id") or p.get("eventId") or ""): p
                for p in live_list
                if p.get("id") or p.get("eventId")
            }
            for ev in snap_events:
                ev_id = str(ev.get("id") or ev.get("eventId") or "")
                if not ev_id:
                    continue
                d = dict(ev)
                d.setdefault("id", ev_id)
                all_by_id[ev_id] = d
                if not self._is_event_live(ev):
                    by_id_live.pop(ev_id, None)
                else:
                    by_id_live[ev_id] = d
            live_list = list(by_id_live.values())
        if not live_list:
            return None
        if len(live_list) == 1:
            single = live_list[0]
            if isinstance(single.get("supersedesEventId"), str) and single["supersedesEventId"]:
                pred_id = single["supersedesEventId"]
                pred_props = self._event_props_durable_by_id(pred_id, coordinate=coordinate)
                if (
                    pred_props is not None
                    and str(pred_props.get("snapshotCoordinate") or "") == coordinate
                    and self._is_event_live(pred_props)
                ):
                    pred_sr = _effective_event_source_revision(pred_props)
                    single_sr = _effective_event_source_revision(single)
                    if pred_sr > 0 and pred_sr == single_sr:
                        raise IncompleteFeedProjectionError(
                            f"ambiguous live readings (tied positive revision {single_sr}) for coordinate {coordinate!r}",
                            operation="resolve_live_reading",
                            target_id=coordinate,
                            reason="ambiguous_live_readings",
                        )
                    if reconcile_chain:
                        self._before_reconcile_chain(coordinate)
                        if pred_sr > single_sr:
                            self._fenced_update_event(
                                str(single["id"]),
                                coordinate=coordinate,
                                fencing_rev=pred_sr,
                                fencing_mode="retire_predecessor",
                                successor_id=pred_id,
                                operation="retire_stale_orphan_reading",
                                props={
                                    "status": "retracted",
                                    "retractedReason": "stale_superseded_orphan",
                                },
                            )
                            return pred_props
                        self._retire_predecessor_reading(pred_id, str(single["id"]))
                    elif pred_sr > single_sr:
                        return pred_props
            return single

        if not hasattr(self.sdk, "_analytic_coord_events_snapshot"):
            all_rows = self.sdk._get_proj().g.ro_query(
                "MATCH (e:Event) WHERE e.snapshotCoordinate = $coord RETURN properties(e)",
                params={"coord": coordinate},
            ).result_set
            for r in all_rows or ():
                if r and isinstance(r[0], Mapping):
                    ev = dict(r[0])
                    ev_id = str(ev.get("id") or ev.get("eventId") or "")
                    if ev_id:
                        ev.setdefault("id", ev_id)
                        all_by_id[ev_id] = ev

        live_by_id = {
            str(p.get("id") or p.get("eventId") or ""): p
            for p in live_list
            if p.get("id") or p.get("eventId")
        }
        for lid, lprops in live_by_id.items():
            all_by_id.setdefault(lid, lprops)
        live_pred: dict[str, str | None] = {}
        for lid, lprops in live_by_id.items():
            seen_walk: set[str] = {lid}
            cur_walk: Mapping[str, Any] = lprops
            nearest_live: str | None = None
            while True:
                pid_raw = cur_walk.get("supersedesEventId")
                pid = str(pid_raw) if isinstance(pid_raw, str) and pid_raw else ""
                if not pid or pid in seen_walk:
                    break
                seen_walk.add(pid)
                if pid in live_by_id:
                    nearest_live = pid
                    break
                inter = all_by_id.get(pid)
                if inter is None:
                    fetched = self._event_props_durable_by_id(pid, coordinate=coordinate)
                    if fetched is not None and str(fetched.get("snapshotCoordinate") or "") == coordinate:
                        inter = fetched
                        all_by_id[pid] = fetched
                if inter is None or str(inter.get("snapshotCoordinate") or "") != coordinate:
                    break
                cur_walk = inter
            live_pred[lid] = nearest_live

        pointed_to = {pid for pid in live_pred.values() if pid is not None}
        heads = [p for lid, p in live_by_id.items() if lid not in pointed_to]
        if len(heads) != 1 or not (heads[0].get("id") or heads[0].get("eventId")):
            raise IncompleteFeedProjectionError(
                f"ambiguous live readings ({len(live_list)}) for coordinate {coordinate!r}",
                operation="resolve_live_reading",
                target_id=coordinate,
                reason="ambiguous_live_readings",
            )
        newest_id = str(heads[0].get("id") or heads[0].get("eventId"))
        chain_newest_to_oldest: list[str] = []
        visited_ids: set[str] = set()
        cur_id: str | None = newest_id
        while cur_id is not None and cur_id not in visited_ids:
            visited_ids.add(cur_id)
            chain_newest_to_oldest.append(cur_id)
            cur_id = live_pred.get(cur_id)
        if len(visited_ids) != len(live_by_id):
            raise IncompleteFeedProjectionError(
                f"ambiguous live readings ({len(live_list)}) for coordinate {coordinate!r}",
                operation="resolve_live_reading",
                target_id=coordinate,
                reason="ambiguous_live_readings",
            )
        chain_oldest_to_newest = list(reversed(chain_newest_to_oldest))
        chain_revs = [_effective_event_source_revision(live_by_id[cid]) for cid in chain_oldest_to_newest]
        winner_sr = max(chain_revs)
        tied_indices = [idx for idx, sr in enumerate(chain_revs) if sr == winner_sr]
        if winner_sr > 0 and len(tied_indices) > 1:
            raise IncompleteFeedProjectionError(
                f"ambiguous live readings (tied positive revision {winner_sr}) for coordinate {coordinate!r}",
                operation="resolve_live_reading",
                target_id=coordinate,
                reason="ambiguous_live_readings",
            )
        winner_idx = tied_indices[-1]
        winner_id = chain_oldest_to_newest[winner_idx]
        if not reconcile_chain:
            return live_by_id[winner_id]

        self._before_reconcile_chain(coordinate)
        for older_id in chain_oldest_to_newest[:winner_idx]:
            self._retire_predecessor_reading(older_id, winner_id)
        for newer_id in reversed(chain_oldest_to_newest[winner_idx + 1:]):
            self._fenced_update_event(
                newer_id,
                coordinate=coordinate,
                fencing_rev=winner_sr,
                fencing_mode="retire_predecessor",
                successor_id=winner_id,
                operation="retire_stale_orphan_reading",
                props={
                    "status": "retracted",
                    "retractedReason": "stale_superseded_orphan",
                },
            )
        return live_by_id[winner_id]

    def _event_props_by_id(self, event_id: str) -> dict[str, Any] | None:
        rows = self.sdk._get_proj().g.ro_query(
            "MATCH (e:Event) WHERE e.id = $eid RETURN properties(e) LIMIT 1",
            params={"eid": event_id},
        ).result_set
        if rows and rows[0] and isinstance(rows[0][0], Mapping):
            return dict(rows[0][0])
        return None

    def _event_props_durable_by_id(
        self, event_id: str, *, coordinate: str = "",
    ) -> dict[str, Any] | None:
        if hasattr(self.sdk, "_analytic_coord_events_snapshot"):
            for ev in self.sdk._analytic_coord_events_snapshot(
                coordinate, extra_event_ids=(event_id,),
            ):
                ev_id = str(ev.get("id") or ev.get("eventId") or "")
                if ev_id == str(event_id):
                    d = dict(ev)
                    d.setdefault("id", ev_id)
                    return d
        return self._event_props_by_id(event_id)

    @staticmethod
    def _is_event_live(props: Mapping[str, Any]) -> bool:
        st = props.get("status")
        est = props.get("eventStatus")
        ended = bool(
            is_terminal_status(
                st if isinstance(st, str) else "",
                bool(props.get("outdated")),
                is_closed=props.get("isClosed"),
                stage_slot=props.get("pipelineSlot"),
            )
            or is_terminal_status(
                est if isinstance(est, str) else "",
                False,
                is_closed=props.get("isClosed"),
                stage_slot=props.get("pipelineSlot"),
            )
        )
        return not (ended or bool(props.get("supersededBy")))

    def _normalize_reading(
        self, reading: AnalyticReading, *, actual_generation: int,
    ) -> AnalyticReading:
        key = reading.snapshot_key
        if key.config_generation is not None and int(key.config_generation) != int(actual_generation):
            raise StaleConfigGenerationError(
                f"reading snapshot_key carries config_generation={key.config_generation}, "
                f"connector {self.connector_id!r} is at {actual_generation}")
        if not key.logical_source_key:
            return replace(
                reading,
                snapshot_key=replace(key, logical_source_key=self.logical_source_key),
            )
        return reading

    @staticmethod
    def _value_props_match(
        existing: Mapping[str, Any], value_props: Mapping[str, Any],
    ) -> bool:
        for k, exp in value_props.items():
            got = existing.get(k)
            if isinstance(exp, Decimal) or (
                isinstance(exp, (int, float))
                and not isinstance(exp, bool)
                and isinstance(got, (int, float, Decimal))
                and not isinstance(got, bool)
            ):
                if isinstance(got, bool) or not isinstance(got, (int, float, Decimal, str)):
                    return False
                try:
                    if Decimal(str(got)) != Decimal(str(exp)):
                        return False
                except Exception:
                    return False
            elif got != exp:
                return False
        return True

    @staticmethod
    def _parse_iso_utc_opt(value: Any) -> datetime | None:
        return _parse_strict_iso_utc(value)

    def _next_unused_event_revision(
        self,
        snapshot_key: SnapshotKey,
        start_revision: int,
        *,
        allow_live_coordinate: bool = False,
        allowed_live_event_id: str | None = None,
    ) -> int:
        """Find the first unused ``:revN`` event ID across graph and Postgres record."""
        coord = snapshot_key.coordinate()
        rev = max(1, int(start_revision))
        used_ids: set[str] = set()
        if hasattr(self.sdk, "_analytic_coord_events_snapshot"):
            for ev in self.sdk._analytic_coord_events_snapshot(coord):
                ev_id = str(ev.get("id") or ev.get("eventId") or "")
                if not ev_id:
                    continue
                if self._is_event_live(ev) and (
                    not allow_live_coordinate
                    or (allowed_live_event_id is not None and ev_id != allowed_live_event_id)
                ):
                    raise StaleSourceRevisionError(
                        f"concurrent_live_reading_exists:{ev_id}:{coord}"
                    )
                used_ids.add(ev_id)
        while True:
            cand_id = snapshot_key.event_id(rev)
            if cand_id not in used_ids:
                cand_props = self._event_props_durable_by_id(cand_id)
                if cand_props is None:
                    return rev
                if self._is_event_live(cand_props) and (
                    not allow_live_coordinate
                    or cand_id != allowed_live_event_id
                ):
                    raise StaleSourceRevisionError(
                        f"concurrent_live_reading_exists:{cand_id}:{coord}"
                    )
            rev += 1

    def _retire_predecessor_reading(
        self, old_event_id: str, new_event_id: str,
    ) -> None:
        new_props = self._event_props_durable_by_id(new_event_id)
        if new_props is None or not self._is_event_live(new_props):
            raise StaleSourceRevisionError(
                f"retire_predecessor_missing_successor:{new_event_id}:{old_event_id}"
            )
        coord = str(new_props.get("snapshotCoordinate") or "").strip()
        old_props = self._event_props_durable_by_id(old_event_id, coordinate=coord)
        if not coord:
            coord = str((old_props or {}).get("snapshotCoordinate") or "").strip()
        if (
            old_props is not None
            and coord
            and str(old_props.get("snapshotCoordinate") or "").strip() not in ("", coord)
        ):
            raise StaleSourceRevisionError(
                f"retire_predecessor_coordinate_mismatch:{old_event_id}:{coord}"
            )
        old_sr = _effective_event_source_revision(old_props) if old_props is not None else 0
        fencing_rev = _effective_event_source_revision(new_props)
        if old_sr > 0 and fencing_rev <= old_sr:
            raise StaleSourceRevisionError(
                f"stale_predecessor_retire:{fencing_rev}<={old_sr}:{old_event_id}"
            )
        if hasattr(self.sdk, "_fenced_update_event"):
            if not coord:
                raise StaleSourceRevisionError(
                    f"retire_predecessor_missing_coordinate:{new_event_id}:{old_event_id}"
                )
            self._fenced_update_event(
                old_event_id,
                coordinate=coord,
                fencing_rev=fencing_rev,
                fencing_mode="retire_predecessor",
                successor_id=new_event_id,
                operation="retire_predecessor_reading",
                props={"status": "superseded", "supersededBy": new_event_id},
            )
            return
        if coord and fencing_rev > 0:
            self._fenced_update_event(
                old_event_id,
                coordinate=coord,
                fencing_rev=fencing_rev,
                fencing_mode="retire_predecessor",
                successor_id=new_event_id,
                operation="retire_predecessor_reading",
                props={"status": "superseded", "supersededBy": new_event_id},
            )
            return
        ws: list[Any] = []
        rs: list[Any] = []
        with _strict_write_scope(ws, rs):
            self.sdk.update_knowledge(
                old_event_id,
                status="superseded",
                supersededBy=new_event_id,
            )
        _assert_write_landed(
            ws, rs, entity_id=old_event_id, operation="retire_predecessor_reading",
            require_non_empty=_has_durable_store(self.sdk))

    def _indicator_of(self, event_id: str) -> str | None:
        rows = self.sdk._get_proj().g.ro_query(
            "MATCH (e:Event)-[:aboutObject]->(o) WHERE e.id = $eid "
            "RETURN o.id LIMIT 1",
            params={"eid": event_id},
        ).result_set
        return str(rows[0][0]) if rows and rows[0] and rows[0][0] else None

    def _reading_to_spec(self, reading: AnalyticReading) -> ReadingSpec:
        return ReadingSpec(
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
            external_coordinate=reading.external_coordinate,
            connector_id=self.connector_id,
            logical_source_key=self.logical_source_key,
        )

    def _create_reading_event(
        self,
        *,
        reading: AnalyticReading,
        snapshot_run_id: str,
        revision: int,
        supersedes_event_id: str | None,
        indicator_id: str,
        event_id_override: str | None = None,
        fencing_revision_override: int | None = None,
        extra_props: Mapping[str, Any] | None = None,
    ) -> str:
        """Mint the ``:Event`` for one reading revision and verify all writes."""
        _validate_reading_value_props(reading.value_props)
        _require_registered_source_kind(reading.source_kind)
        if reading.external_coordinate:
            _refuse_person_coordinate(reading.external_coordinate)

        # Upsert Source BEFORE Event so a Source write refusal leaves no orphan Event.
        _wire_source_node(
            self.sdk,
            source_url=reading.source_uri,
            source_kind=reading.source_kind,
        )

        self._before_create_reading_event(
            reading=reading,
            snapshot_run_id=snapshot_run_id,
            revision=revision,
            supersedes_event_id=supersedes_event_id,
        )

        coord = reading.snapshot_key.coordinate()
        origin_sr = self._fencing_revision_for_run(snapshot_run_id)
        if fencing_revision_override is not None and int(fencing_revision_override) > 0:
            fencing_rev = int(fencing_revision_override)
        else:
            fencing_rev = origin_sr
        props: dict[str, Any] = {
            "startedAt": reading.started_at,
            "periodStart": reading.window_start,
            "periodEnd": reading.window_end,
            "observedAt": reading.observed_at,
            "definitionVersion": reading.definition_version,
            "snapshotCoordinate": coord,
            "originKey": coord,
            "snapshotRunId": snapshot_run_id,
            "revision": revision,
            "payloadHash": reading.payload_hash,
            "admissionScope": reading.admission_scope,
            "orgId": self.org_id,
            "connectorId": self.connector_id,
            "logicalSourceKey": self.logical_source_key,
            "sourceUrl": reading.source_uri,
            "sourceKind": reading.source_kind,
            **_coordinate_prop(reading.external_coordinate),
        }
        stored_sr = origin_sr if origin_sr > 0 else fencing_rev
        if stored_sr > 0:
            props["sourceRevision"] = stored_sr
        if supersedes_event_id:
            props["supersedesEventId"] = supersedes_event_id
        props = {**dict(reading.value_props), **(dict(extra_props) if extra_props else {}), **props}

        ws: list[Any] = []
        rs: list[Any] = []
        target_event_id = event_id_override or reading.snapshot_key.event_id(revision)
        if fencing_rev > 0 or hasattr(self.sdk, "_fenced_create_event"):
            if not hasattr(self.sdk, "_fenced_create_event"):
                raise RuntimeError("sdk lacks _fenced_create_event for fenced analytic write")
            with _strict_write_scope(ws, rs), getattr(
                    self.sdk, "_connector_ownership_write_scope",
                    contextlib.nullcontext)():
                event = self.sdk._fenced_create_event(
                    f"{reading.indicator_slug} reading",
                    "measurement",
                    _server_id=target_event_id,
                    aboutObject=indicator_id,
                    fencing_coordinate=coord,
                    fencing_revision=fencing_rev,
                    fencing_check=self._active_write_fence(),
                    allow_same_id_repair=bool(event_id_override),
                    **props,
                )
        else:
            with _strict_write_scope(ws, rs), getattr(
                    self.sdk, "_connector_ownership_write_scope",
                    contextlib.nullcontext)():
                event = self.sdk._create_event(
                    f"{reading.indicator_slug} reading",
                    "measurement",
                    _server_id=target_event_id,
                    aboutObject=indicator_id,
                    **props,
                )
        event_id = event.get("id") or event.get("eventId")
        if not event_id:
            raise IncompleteFeedProjectionError(
                f"failed to mint a reading Event for {reading.indicator_slug!r}")
        event_id = str(event_id)
        _assert_write_landed(
            ws, rs, entity_id=event_id, operation="create_reading_event",
            require_non_empty=_has_durable_store(self.sdk))
        if reading.external_coordinate and is_coordinate_tombstoned(
            self.cp,
            org_id=self.org_id,
            external_coordinate=reading.external_coordinate,
            connector_id=self.connector_id,
            logical_source_key=self.logical_source_key,
        ):
            _compensate_tombstoned_event(self.sdk, event_id)
            return ""
        try:
            self._after_create_reading_event(
                event_id=event_id,
                reading=reading,
                snapshot_run_id=snapshot_run_id,
                revision=revision,
                supersedes_event_id=supersedes_event_id,
            )
        except BaseException:
            if not event_id_override:
                if fencing_rev > 0 or hasattr(self.sdk, "_fenced_update_event"):
                    with contextlib.suppress(StaleSourceRevisionError):
                        self._fenced_update_event(
                            event_id,
                            coordinate=coord,
                            fencing_rev=fencing_rev,
                            fencing_mode="compensate_orphan",
                            expected_snapshot_run_id=snapshot_run_id,
                            use_active_fence=False,
                            operation="compensate_stale_orphan_reading",
                            props={
                                "status": "retracted",
                                "retractedReason": "stale_fence_compensated",
                            },
                        )
                else:
                    self._retire_stale_orphan_reading(event_id, reason="stale_fence_compensated")
            raise
        _verify_reading_edges(
            self.sdk,
            source_url=reading.source_uri,
            event_id=event_id,
            indicator_id=indicator_id,
        )
        return event_id

    def project_reading_event(
        self,
        *,
        reading: AnalyticReading,
        snapshot_run_id: str,
        revision: int = 1,
    ) -> dict[str, Any]:
        """Project one reading revision (idempotent on logical coordinate + content parity)."""
        _validate_reading_value_props(reading.value_props)
        generation = self._generation()
        reading = self._normalize_reading(reading, actual_generation=generation)
        if reading.external_coordinate:
            _refuse_person_coordinate(reading.external_coordinate)
            if is_coordinate_tombstoned(
                self.cp,
                org_id=self.org_id,
                external_coordinate=reading.external_coordinate,
                connector_id=self.connector_id,
                logical_source_key=self.logical_source_key,
            ):
                return {
                    "event_id": None,
                    "indicator_id": None,
                    "revision": 0,
                    "created": False,
                    "tombstoned": True,
                }

        coord = reading.snapshot_key.coordinate()
        incoming_sr = self._fencing_revision_for_run(snapshot_run_id)
        existing = self._live_reading_props(coord, reconcile_chain=True)
        if existing is not None and existing.get("id"):
            old_event_id = str(existing["id"])
            stored_hash = existing.get("payloadHash")
            same_content = (
                stored_hash is not None
                and stored_hash == reading.payload_hash
                and self._value_props_match(existing, reading.value_props)
                and str(existing.get("definitionVersion") or "") == str(reading.definition_version)
                and str(existing.get("admissionScope") or "org:default") == str(reading.admission_scope)
            )
            if same_content:
                indicator_id = self._indicator_of(old_event_id)
                if indicator_id is None:
                    indicator_id = _ensure_indicator(
                        self.sdk, self._reading_to_spec(reading))
                has_ref = _has_source_references_edge(
                    self.sdk, source_url=reading.source_uri, event_id=old_event_id)
                has_about = _has_about_object_edge(
                    self.sdk, event_id=old_event_id, indicator_id=indicator_id)
                existing_rev = int(existing.get("revision") or 1)
                existing_sr = _effective_event_source_revision(existing)
                if not has_ref:
                    sup_id = existing.get("supersedesEventId")
                    repair_fencing_rev = (
                        incoming_sr
                        if incoming_sr > 0
                        else (existing_sr if existing_sr > 0 else None)
                    )
                    repair_reading = reading
                    ex_obs_raw = existing.get("observedAt")
                    ex_obs_dt = self._parse_iso_utc_opt(ex_obs_raw)
                    inc_obs_dt = self._parse_iso_utc_opt(reading.observed_at)
                    if ex_obs_dt is not None and (inc_obs_dt is None or ex_obs_dt > inc_obs_dt):
                        repair_reading = replace(reading, observed_at=str(ex_obs_raw))
                    repair_extra: dict[str, Any] = {}
                    origin_run_id = str(existing.get("snapshotRunId") or "")
                    origin_run_sr = self._fencing_revision_for_run(origin_run_id) if origin_run_id else 0
                    if incoming_sr > 0 and incoming_sr > existing_sr and origin_run_sr <= 0:
                        repair_extra["lastVerifiedSourceRevision"] = incoming_sr
                        _obs_cands: list[tuple[datetime, str]] = []
                        for _raw_obs in (
                            existing.get("observedAt"),
                            existing.get("lastVerifiedObservedAt"),
                            reading.observed_at,
                        ):
                            _dt_obs = self._parse_iso_utc_opt(_raw_obs)
                            if _dt_obs is not None and isinstance(_raw_obs, str):
                                _obs_cands.append((_dt_obs, _raw_obs))
                        if _obs_cands:
                            repair_extra["lastVerifiedObservedAt"] = max(_obs_cands, key=lambda pair: pair[0])[1]
                    repaired = self._create_reading_event(
                        reading=repair_reading,
                        snapshot_run_id=str(existing.get("snapshotRunId") or snapshot_run_id),
                        revision=existing_rev,
                        supersedes_event_id=sup_id if isinstance(sup_id, str) and sup_id else None,
                        indicator_id=indicator_id,
                        event_id_override=old_event_id,
                        fencing_revision_override=repair_fencing_rev,
                        extra_props=repair_extra or None,
                    )
                    if not repaired:
                        return {
                            "erased": True,
                            "event_id": None,
                            "indicator_id": None,
                            "revision": 0,
                            "created": False,
                            "tombstoned": True,
                        }
                    repaired_props = self._event_props_durable_by_id(old_event_id, coordinate=coord)
                    existing_sr = max(existing_sr, _effective_event_source_revision(repaired_props))
                elif not has_about:
                    _repair_about_object_edge(
                        self.sdk, event_id=old_event_id, indicator_id=indicator_id)
                _verify_reading_edges(
                    self.sdk,
                    source_url=reading.source_uri,
                    event_id=old_event_id,
                    indicator_id=indicator_id,
                )
                verify_props: dict[str, Any] = {}
                if incoming_sr > 0 and incoming_sr > existing_sr:
                    verify_props["lastVerifiedSourceRevision"] = incoming_sr
                    incoming_obs_dt = self._parse_iso_utc_opt(reading.observed_at)
                    if incoming_obs_dt is not None:
                        existing_obs_dts = [
                            dt
                            for dt in (
                                self._parse_iso_utc_opt(existing.get("observedAt")),
                                self._parse_iso_utc_opt(existing.get("lastVerifiedObservedAt")),
                            )
                            if dt is not None
                        ]
                        if not existing_obs_dts or incoming_obs_dt > max(existing_obs_dts):
                            verify_props["lastVerifiedObservedAt"] = reading.observed_at
                if verify_props:
                    self._fenced_update_event(
                        old_event_id,
                        coordinate=coord,
                        fencing_rev=incoming_sr,
                        fencing_mode="strict_lt",
                        operation="record_verified_source_revision",
                        props=verify_props,
                    )
                return {
                    "event_id": old_event_id,
                    "indicator_id": indicator_id,
                    "revision": existing_rev,
                    "created": False,
                }
            return self.supersede_reading_event(
                old_event_id=old_event_id,
                old_revision=int(existing.get("revision") or 1),
                reading=reading,
                snapshot_run_id=snapshot_run_id,
            )

        if incoming_sr <= 0 and hasattr(self.sdk, "_analytic_coord_events_snapshot"):
            max_hist_sr = max(
                (
                    _effective_event_source_revision(ev)
                    for ev in self.sdk._analytic_coord_events_snapshot(coord)
                ),
                default=0,
            )
            if max_hist_sr > 0:
                raise StaleSourceRevisionError(
                    f"stale_create_source_revision:{incoming_sr}<={max_hist_sr}:{coord}"
                )
        indicator_id = _ensure_indicator(self.sdk, self._reading_to_spec(reading))
        alloc_rev = self._next_unused_event_revision(
            reading.snapshot_key, revision, allow_live_coordinate=False,
        )
        event_id = self._create_reading_event(
            reading=reading,
            snapshot_run_id=snapshot_run_id,
            revision=alloc_rev,
            supersedes_event_id=None,
            indicator_id=indicator_id,
        )
        if not event_id:
            return {
                "erased": True,
                "event_id": None,
                "indicator_id": None,
                "revision": 0,
                "created": False,
                "tombstoned": True,
            }
        return {
            "event_id": event_id,
            "indicator_id": indicator_id,
            "revision": alloc_rev,
            "created": True,
        }

    def supersede_reading_event(
        self,
        *,
        old_event_id: str,
        old_revision: int,
        reading: AnalyticReading,
        snapshot_run_id: str,
    ) -> dict[str, Any]:
        """Mint revision ``old_revision + 1`` and retire the predecessor (Ontology §3.2)."""
        _validate_reading_value_props(reading.value_props)
        generation = self._generation()
        reading = self._normalize_reading(reading, actual_generation=generation)
        if reading.external_coordinate:
            _refuse_person_coordinate(reading.external_coordinate)
            if is_coordinate_tombstoned(
                self.cp,
                org_id=self.org_id,
                external_coordinate=reading.external_coordinate,
                connector_id=self.connector_id,
                logical_source_key=self.logical_source_key,
            ):
                return {
                    "event_id": None,
                    "indicator_id": None,
                    "revision": 0,
                    "created": False,
                    "tombstoned": True,
                }

        old_props = self._event_props_durable_by_id(
            old_event_id, coordinate=reading.snapshot_key.coordinate(),
        )
        if old_props is None:
            raise LookupError(f"reading {old_event_id!r} does not exist")
        if not self._is_event_live(old_props):
            raise ValueError(
                f"reading {old_event_id!r} is already retired/superseded and "
                "cannot be superseded")
        if int(old_props.get("revision") or 0) != int(old_revision):
            raise ValueError(
                f"old_revision mismatch for reading {old_event_id!r}: stored "
                f"{old_props.get('revision')!r}, got {old_revision!r}")
        coord = reading.snapshot_key.coordinate()
        if (
            str(old_props.get("orgId") or "") != str(self.org_id)
            or str(old_props.get("logicalSourceKey") or "") != str(self.logical_source_key)
            or str(old_props.get("snapshotCoordinate") or "") != coord
            or str(old_props.get("definitionVersion") or "") != str(reading.definition_version)
            or str(old_props.get("admissionScope") or "org:default") != str(reading.admission_scope)
        ):
            raise ValueError(
                f"reading {old_event_id!r} identity/scope/version does not match "
                "replacement reading — refusing cross-series supersession")

        old_sr = _effective_event_source_revision(old_props)
        incoming_sr = self._fencing_revision_for_run(snapshot_run_id)
        if old_sr > 0 and incoming_sr <= old_sr:
            raise StaleSourceRevisionError(
                f"stale_supersede_source_revision:{incoming_sr}<={old_sr}:{coord}"
            )

        indicator_id = self._indicator_of(old_event_id)
        if indicator_id is None and self._event_props_by_id(old_event_id) is None:
            indicator_id = _ensure_indicator(self.sdk, self._reading_to_spec(reading))
        if indicator_id is None:
            raise LookupError(
                f"reading {old_event_id!r} is not wired to an indicator, so it "
                "cannot be superseded correctly")

        next_rev = self._next_unused_event_revision(
            reading.snapshot_key,
            old_revision + 1,
            allow_live_coordinate=True,
            allowed_live_event_id=old_event_id,
        )
        # Mint and verify the successor BEFORE touching the predecessor.
        new_event_id = self._create_reading_event(
            reading=reading,
            snapshot_run_id=snapshot_run_id,
            revision=next_rev,
            supersedes_event_id=old_event_id,
            indicator_id=indicator_id,
        )
        if not new_event_id:
            return {
                "erased": True,
                "event_id": None,
                "indicator_id": None,
                "revision": 0,
                "created": False,
                "tombstoned": True,
            }

        self._retire_predecessor_reading(old_event_id, new_event_id)
        return {
            "event_id": new_event_id,
            "indicator_id": indicator_id,
            "revision": next_rev,
            "created": True,
        }


# ── five-surface non-resurrecting erasure ──────────────────────────────────

def _erase_tokens(external_coordinate: str,
                  scrub_tokens: Iterable[str]) -> set[str]:
    """Every spelling of the erased coordinate that must be scrubbed."""
    tokens = {external_coordinate}
    _, sep, suffix = external_coordinate.rpartition(":")
    if sep and len(suffix) >= 4:
        tokens.add(suffix)
    tokens |= {t for t in scrub_tokens if t}
    return tokens


def _token_boundary_patterns(tokens: set[str]) -> list[re.Pattern[str]]:
    ordered = sorted((t for t in tokens if t), key=len, reverse=True)
    return [
        re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(tok)}(?![A-Za-z0-9_-])")
        for tok in ordered
    ]


def _key_scrub_patterns(tokens: set[str]) -> list[re.Pattern[str]]:
    """Hyphen-separated delivery keys treat '-' as a token boundary."""
    ordered = sorted((t for t in tokens if t), key=len, reverse=True)
    return [
        re.compile(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])")
        for tok in ordered
    ]


def _key_scrub(value: str, tokens: set[str]) -> str:
    out = value
    for pat in _key_scrub_patterns(tokens):
        out = pat.sub(ERASED_MARKER, out)
    return out


def _erasure_numeric_tokens(tokens: set[str]) -> list[Decimal]:
    numeric_re = re.compile(
        r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?$")
    found: list[Decimal] = []
    for tok in tokens:
        if len(tok) > 200 or not numeric_re.fullmatch(tok):
            continue
        try:
            value = Decimal(tok)
        except (InvalidOperation, ValueError):
            continue
        if value.is_finite():
            found.append(value)
    return found


def _erasure_numeric_value(node: Any) -> Decimal | None:
    if isinstance(node, bool):
        return None
    if isinstance(node, (int, float, Decimal)):
        try:
            value = Decimal(str(node))
        except (InvalidOperation, ValueError):
            return None
        return value if value.is_finite() else None
    if isinstance(node, str) and len(node) <= 200:
        numeric_re = re.compile(
            r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?$")
        if numeric_re.fullmatch(node):
            try:
                value = Decimal(node)
            except (InvalidOperation, ValueError):
                return None
            return value if value.is_finite() else None
    return None


def _scrub_erasure(value: Any, tokens: set[str]) -> Any:
    """Permissive erasure scrub: hyphen-adjacent tokens are erased too."""
    patterns = _key_scrub_patterns(tokens)
    numeric_tokens = _erasure_numeric_tokens(tokens)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            out = node
            for pat in patterns:
                if pat.search(out):
                    out = pat.sub(ERASED_MARKER, out)
            if out == node:
                numeric = _erasure_numeric_value(node)
                if numeric is not None and any(
                        numeric == tok for tok in numeric_tokens):
                    return ERASED_MARKER
            return out
        if isinstance(node, (int, float, Decimal)) and not isinstance(node, bool):
            numeric = _erasure_numeric_value(node)
            if numeric is not None and any(
                    numeric == tok for tok in numeric_tokens):
                return ERASED_MARKER
            return node
        if isinstance(node, Mapping):
            return {
                (_walk(k) if isinstance(k, str) else k): _walk(v)
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, tuple):
            return tuple(_walk(v) for v in node)
        return node

    return _walk(value)


def _contains_any_erasure(value: Any, tokens: set[str]) -> bool:
    patterns = _key_scrub_patterns(tokens)
    numeric_tokens = _erasure_numeric_tokens(tokens)

    def _walk(node: Any) -> bool:
        if isinstance(node, str):
            if any(pat.search(node) is not None for pat in patterns):
                return True
            numeric = _erasure_numeric_value(node)
            return numeric is not None and any(
                numeric == tok for tok in numeric_tokens)
        if isinstance(node, (int, float, Decimal)) and not isinstance(node, bool):
            numeric = _erasure_numeric_value(node)
            return numeric is not None and any(
                numeric == tok for tok in numeric_tokens)
        if isinstance(node, Mapping):
            return any(
                (isinstance(k, str) and _walk(k)) or _walk(v)
                for k, v in node.items()
            )
        if isinstance(node, (list, tuple)):
            return any(_walk(v) for v in node)
        return False

    return _walk(value)


def _scrub(value: Any, tokens: set[str]) -> Any:
    """Recursively replace identifier-bounded token occurrences with :data:`ERASED_MARKER`."""
    patterns = _token_boundary_patterns(tokens)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            out = node
            for pat in patterns:
                if pat.search(out):
                    out = pat.sub(ERASED_MARKER, out)
            return out
        if isinstance(node, Mapping):
            return {
                (_walk(k) if isinstance(k, str) else k): _walk(v)
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [_walk(v) for v in node]
        if isinstance(node, tuple):
            return tuple(_walk(v) for v in node)
        return node

    return _walk(value)


def _contains_any(value: Any, tokens: set[str]) -> bool:
    """Check identifier-bounded token occurrences in string values and mapping keys."""
    patterns = _token_boundary_patterns(tokens)

    def _walk(node: Any) -> bool:
        if isinstance(node, str):
            return any(pat.search(node) is not None for pat in patterns)
        if isinstance(node, Mapping):
            return any(
                (isinstance(k, str) and _walk(k)) or _walk(v)
                for k, v in node.items()
            )
        if isinstance(node, (list, tuple)):
            return any(_walk(v) for v in node)
        return False

    return _walk(value)


def _lookup_entity_scope_props(sdk: Any, entity_id: str) -> dict[str, Any] | None:
    """Static-literal lookup of scope ownership properties for one entity id."""
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Point) WHERE n.id = $eid RETURN properties(n) "
        "UNION ALL MATCH (n:Subject) WHERE n.id = $eid RETURN properties(n) "
        "UNION ALL MATCH (n:Object) WHERE n.id = $eid RETURN properties(n) "
        "UNION ALL MATCH (n:Source) WHERE n.id = $eid RETURN properties(n) "
        "UNION ALL MATCH (n:Event) WHERE n.id = $eid RETURN properties(n)",
        params={"eid": entity_id},
    ).result_set
    for row in rows:
        if row and isinstance(row[0], Mapping):
            return dict(row[0])
    return None


def _sweep_coordinate_entities(sdk: Any, external_coordinate: str) -> list[tuple[str, dict[str, Any]]]:
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Point) WHERE n.externalCoordinate = $coord RETURN n.id, properties(n) "
        "UNION ALL MATCH (n:Subject) WHERE n.externalCoordinate = $coord RETURN n.id, properties(n) "
        "UNION ALL MATCH (n:Object) WHERE n.externalCoordinate = $coord RETURN n.id, properties(n) "
        "UNION ALL MATCH (n:Source) WHERE n.externalCoordinate = $coord RETURN n.id, properties(n) "
        "UNION ALL MATCH (n:Event) WHERE n.externalCoordinate = $coord RETURN n.id, properties(n)",
        params={"coord": external_coordinate},
    ).result_set
    out: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        if row and row[0]:
            props = dict(row[1]) if len(row) > 1 and isinstance(row[1], Mapping) else {}
            out.append((str(row[0]), props))
    return out


def _entity_in_erasure_scope(
    props: Mapping[str, Any],
    *,
    org_id: str,
    connector_id: str | None,
    logical_source_key: str,
    external_coordinate: str,
    admission_scope: str | None,
) -> tuple[bool, str]:
    """Fail-closed check requiring explicit org + connector/source ownership proof."""
    node_coord = props.get("externalCoordinate")
    if node_coord != external_coordinate:
        return (
            False,
            f"externalCoordinate mismatch (node has {node_coord!r}, "
            f"expected {external_coordinate!r})",
        )
    node_org = props.get("orgId")
    if node_org is None or str(node_org) != str(org_id):
        return (
            False,
            f"orgId mismatch or missing (node has {node_org!r}, expected {org_id!r})",
        )
    node_source_key = props.get("logicalSourceKey")
    node_conn = props.get("connectorId")
    if node_source_key is not None and str(node_source_key) != logical_source_key:
        return (
            False,
            f"logicalSourceKey mismatch (node has {node_source_key!r}, "
            f"expected {logical_source_key!r})",
        )
    if (
        node_conn is not None
        and connector_id
        and str(node_conn) != str(connector_id)
        and str(node_source_key or "") != logical_source_key
    ):
        return (
            False,
            f"connectorId mismatch (node has {node_conn!r}, "
            f"expected {connector_id!r})",
        )
    snap_coord = props.get("snapshotCoordinate")
    allowed_prefixes = [f"{logical_source_key}:"]
    if connector_id:
        allowed_prefixes.append(f"{connector_id}:")
    if isinstance(snap_coord, str) and snap_coord and not any(
        snap_coord.startswith(p) for p in allowed_prefixes
    ):
        return (
            False,
            f"snapshotCoordinate {snap_coord!r} does not belong to "
            f"{logical_source_key!r} / {connector_id!r}",
        )
    has_ownership_binding = (
        (node_source_key is not None and str(node_source_key) == logical_source_key)
        or (bool(connector_id) and node_conn is not None and str(node_conn) == str(connector_id))
        or (
            isinstance(snap_coord, str)
            and bool(snap_coord)
            and any(snap_coord.startswith(p) for p in allowed_prefixes)
        )
    )
    if not has_ownership_binding:
        return (
            False,
            "missing ownership binding (logicalSourceKey, connectorId, or "
            "scoped snapshotCoordinate required)",
        )
    node_scope = props.get("admissionScope")
    if (
        admission_scope is not None
        and node_scope is not None
        and str(node_scope) != str(admission_scope)
    ):
        return (
            False,
            f"admissionScope mismatch (node has {node_scope!r}, "
            f"expected {admission_scope!r})",
        )
    return True, ""


def erase_customer_pii(
    cp: Any,
    *,
    sdk: Any = None,
    org_id: str,
    connector_id: str,
    external_coordinate: str,
    logical_source_key: str | None = None,
    graph_entity_ids: Iterable[str] = (),
    dead_letter_buffer: list | None = None,
    record_redact_cb: Callable[[str], None] | None = None,
    vector_purge_cb: Callable[[str], None] | None = None,
    scrub_tokens: Iterable[str] = (),
    reason: str = "gdpr_erasure",
) -> ErasureReport:
    """Erase one customer coordinate across ALL FIVE persistence surfaces.

    Ordering guarantees:
    1. **Pre-mutation authorization check**: every caller-supplied entity in
       ``graph_entity_ids`` MUST belong to the authorized
       ``(org_id, connector_id / logical_source_key, external_coordinate)``
       scope. Any mismatch raises :class:`ValueError` BEFORE writing the
       tombstone, deleting rows, scrubbing runs/cursors, deleting entities, or
       invoking callbacks.
    2. **Tombstone FIRST**: persisted in ``connector_erasure_tombstones`` keyed
       on ``(org_id, logical_source_key, external_coordinate)`` BEFORE deleting
       rows/entities, so concurrent writers immediately observe it and
       disconnect/reconnect under a new ``connector_id`` preserves it.
    3. **Paged staging deletion + run watermark scrubbing**: keyset-paginated
       across ALL rows and ALL runs (never capped at 1,000).
    4. **Verified journaled graph deletion**: deletes validated in-scope
       entities via ``sdk._delete_entity`` and asserts each delete mutation
       landed in the durable record/journal.
    5. **Cursor/error/dead-letter/vector scrub** + post-erasure staging re-sweep
       to catch any row that raced tombstone visibility.
    """
    if not isinstance(org_id, str) or not org_id.strip():
        raise ValueError("erase_customer_pii requires a non-empty org_id")
    if not isinstance(external_coordinate, str) or not external_coordinate.strip():
        raise ValueError(
            "erase_customer_pii requires a non-empty external_coordinate")

    connector = sc.connector_by_id(cp, org_id, connector_id) if connector_id else None
    effective_source_key = _resolve_logical_source_key(
        cp,
        org_id=org_id,
        connector_id=connector_id,
        logical_source_key=logical_source_key,
        connector_row=connector,
    )
    expected_scope = (connector or {}).get("admission_scope") or None

    requested_ids = sorted({str(eid) for eid in graph_entity_ids if eid})
    if requested_ids and sdk is None:
        raise ValueError(
            "erase_customer_pii cannot validate or erase graph_entity_ids "
            "without sdk")

    # ── pre-mutation scope validation (refuse before ANY mutation) ────────
    validated_ids: set[str] = set()
    if sdk is not None:
        for eid in requested_ids:
            props = _lookup_entity_scope_props(sdk, eid)
            if props is None:
                # Entity already absent (idempotent retry); do not fail retry,
                # nothing to delete.
                continue
            ok, why = _entity_in_erasure_scope(
                props,
                org_id=org_id,
                connector_id=connector_id,
                logical_source_key=effective_source_key,
                external_coordinate=external_coordinate,
                admission_scope=expected_scope,
            )
            if not ok:
                raise ValueError(
                    f"refusing to erase graph entity {eid!r}: outside "
                    f"authorized scope ({why})")
            validated_ids.add(eid)

        for swept_id, swept_props in _sweep_coordinate_entities(
            sdk, external_coordinate
        ):
            ok, _why = _entity_in_erasure_scope(
                swept_props,
                org_id=org_id,
                connector_id=connector_id,
                logical_source_key=effective_source_key,
                external_coordinate=external_coordinate,
                admission_scope=expected_scope,
            )
            if ok:
                validated_ids.add(swept_id)

    tokens = _erase_tokens(external_coordinate, scrub_tokens)
    report = ErasureReport(
        external_coordinate=external_coordinate,
        logical_source_key=effective_source_key,
    )

    # ── surface 1a: durable tombstone FIRST (blocks concurrent writers) ───
    report.tombstone_recorded = sc.erasure_tombstone_add(
        cp,
        org_id=org_id,
        connector_id=connector_id if connector is not None else None,
        logical_source_key=effective_source_key,
        external_coordinate=external_coordinate,
        reason=reason,
    )

    # ── surface 1b: staging rows (keyset-paginated past 1,000) ────────────
    if connector_id:
        report.snapshot_rows_deleted = sc.snapshot_rows_delete_by_coordinate(
            cp,
            org_id=org_id,
            connector_id=connector_id,
            external_coordinate=external_coordinate,
        )

    # ── surface 2: ALL run watermark cursors (keyset-paginated past 1,000) ─
    if connector_id:
        for run in sc.snapshot_runs_iter_all(
            cp, org_id=org_id, connector_id=connector_id
        ):
            snapshot = run.get("watermark_cursor_snapshot")
            if not isinstance(snapshot, Mapping) or not _contains_any_erasure(snapshot, tokens):
                continue
            ok = sc.snapshot_run_update(
                cp,
                str(run["run_id"]),
                org_id=org_id,
                watermark_cursor_snapshot=_scrub_erasure(dict(snapshot), tokens),
            )
            if not ok:
                raise RuntimeError(
                    f"failed to scrub watermark_cursor_snapshot on run "
                    f"{run.get('run_id')!r}")
            report.runs_scrubbed += 1

    # ── surface 3: graph entities (verified journaled delete) + record cb ─
    if sdk is not None:
        # Re-sweep after tombstone persisted to catch any concurrent writer
        # that landed between validation and tombstone creation.
        for swept_id, swept_props in _sweep_coordinate_entities(
            sdk, external_coordinate
        ):
            ok, _why = _entity_in_erasure_scope(
                swept_props,
                org_id=org_id,
                connector_id=connector_id,
                logical_source_key=effective_source_key,
                external_coordinate=external_coordinate,
                admission_scope=expected_scope,
            )
            if ok:
                validated_ids.add(swept_id)

        for entity_id in sorted(validated_ids):
            ws: list[Any] = []
            rs: list[Any] = []
            with _strict_write_scope(ws, rs):
                deleted = sdk._delete_entity(entity_id)
            _assert_write_landed(
                ws, rs, entity_id=entity_id, operation="erase_graph_entity")
            if deleted:
                report.graph_entities_deleted += 1

    if record_redact_cb is not None:
        record_redact_cb(external_coordinate)
        report.record_redacted = True

    # ── surface 4: connector sync_cursor and last_error buffers (CAS retry) ─
    if connector_id:
        scrub_receipt = sc.scrub_connector_sync_erasure(
            cp, org_id=org_id, connector_id=connector_id,
            tokens=sorted(t for t in tokens if t))
        report.cursor_scrubbed = (
            report.cursor_scrubbed
            or bool(scrub_receipt.get("cursor_scrubbed")))
        report.error_scrubbed = (
            report.error_scrubbed
            or bool(scrub_receipt.get("error_scrubbed")))
        for _attempt in range(3):
            latest_conn = sc.connector_by_id(cp, org_id, connector_id)
            if latest_conn is None:
                break
            patch_kwargs: dict[str, Any] = {}
            cursor = latest_conn.get("sync_cursor")
            if isinstance(cursor, Mapping) and _contains_any_erasure(cursor, tokens):
                patch_kwargs["sync_cursor"] = _scrub_erasure(dict(cursor), tokens)
            last_err = latest_conn.get("last_error")
            if isinstance(last_err, str) and _contains_any_erasure(last_err, tokens):
                patch_kwargs["last_error"] = _scrub_erasure(last_err, tokens)
            if not patch_kwargs:
                break
            if latest_conn.get("config_generation") is not None:
                patch_kwargs["expected_config_generation"] = latest_conn["config_generation"]
            if sc.connector_update(cp, org_id, connector_id, **patch_kwargs):
                report.cursor_scrubbed = report.cursor_scrubbed or ("sync_cursor" in patch_kwargs)
                report.error_scrubbed = report.error_scrubbed or ("last_error" in patch_kwargs)
                break
        else:
            raise RuntimeError(
                f"failed to scrub connector {connector_id!r} buffers after CAS retries")
        sc.connector_sync_jobs_scrub(
            cp, org_id=org_id,
            scrub=lambda value: _scrub_erasure(value, tokens),
            key_scrub=lambda value: _scrub_erasure(value, tokens),
            connector_id=connector_id)
        sc.connector_sync_idempotency_keys_scrub(
            cp, org_id=org_id,
            scrub=lambda value: _scrub_erasure(value, tokens),
            connector_id=connector_id)

    # ── surface 5: dead-letter buffer + vector index ──────────────────────
    if dead_letter_buffer is not None:
        kept = [
            entry for entry in dead_letter_buffer
            if not _contains_any_erasure(entry, tokens)
        ]
        report.dead_letter_scrubbed = len(dead_letter_buffer) - len(kept)
        dead_letter_buffer[:] = kept
    if vector_purge_cb is not None:
        vector_purge_cb(external_coordinate)
        report.vector_purged = True

    # Defense-in-depth post-erasure staging re-sweep for concurrent writers.
    if connector_id:
        report.snapshot_rows_deleted += sc.snapshot_rows_delete_by_coordinate(
            cp,
            org_id=org_id,
            connector_id=connector_id,
            external_coordinate=external_coordinate,
        )
    return report


def reconcile_erased_after_rebuild(
    cp: Any,
    sdk: Any,
    *,
    org_id: str,
    connector_id: str | None = None,
    logical_source_key: str | None = None,
) -> int:
    """Re-enforce durable tombstones against a rebuilt graph.

    Journaled ``EntityMutated(op='delete')`` records already prevent
    resurrection on normal ``rebuild_all`` / ``rebuild_from_record`` replays;
    this defense-in-depth sweep ensures any pre-existing or out-of-band entity
    carrying a tombstoned ``externalCoordinate`` is removed after replay too.
    """
    effective_key = _resolve_logical_source_key(
        cp,
        org_id=org_id,
        connector_id=connector_id,
        logical_source_key=logical_source_key,
    )
    tombstones = sc.erasure_tombstones_for_connector(
        cp,
        org_id=org_id,
        connector_id=connector_id,
        logical_source_key=effective_key,
    )
    removed = 0
    for row in tombstones:
        coord = row.get("external_coordinate")
        if not coord:
            continue
        for swept_id, swept_props in _sweep_coordinate_entities(sdk, str(coord)):
            ok, _why = _entity_in_erasure_scope(
                swept_props,
                org_id=org_id,
                connector_id=connector_id,
                logical_source_key=effective_key,
                external_coordinate=str(coord),
                admission_scope=None,
            )
            if not ok:
                continue
            ws: list[Any] = []
            rs: list[Any] = []
            with _strict_write_scope(ws, rs):
                deleted = sdk._delete_entity(swept_id)
            if deleted:
                _assert_write_landed(
                    ws, rs, entity_id=swept_id, operation="reconcile_erased")
                removed += 1
    return removed
