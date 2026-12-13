"""Pack-declared enforcement — the ONE shared seam (#1934, epic #1891 slice 3).

Resolves the manifest enforcement ladder (``warn | retry | block``) through a
single primitive consumed by the extraction-side kind classifier's near-miss
hook (the classifier passes NAMESPACED index kinds — see below). The SDK write
path's ``create_operator`` does NOT call ``resolve_enforcement``: it performs
its own inline bare-predicate relation check (warn-not-block), importing only
``emit_violation``/``warning_for_relation`` for the warn path — see sdk.py.
Prior state: ``PackManifest.enforcement_for*`` was validated at load but had
ZERO production call sites — the ladder was dead config. This module completes
the deferred "extractor-retry semantics layer" (the kind/relation arms — the
chain-only legacy ladder ``domain_validators.resolve_rule_severity`` remains
live in commit_schema for chain.enforcement, unaware of this seam's
``extraction.enforcement.chains`` rung; the two ladders are NOT reconciled
here — pre-existing #405 boundary) and the write-path warn-not-block hook
(2026-08-05 governance D1/D2: warn-not-block default; ``block`` stays out of
scope — per-pack opt-in at most, adversarial over-constraint risk).

Non-str kinds (e.g. a numeric id) are tolerated by the bare scan's dict ops
and resolve to the cross-pack default (warn) — the namespaced branch is
reached only for ``str`` inputs, preserving the never-raise contract.

Resolution order (single source of truth):
    kind:     kindDefs[].enforcement → extraction.enforcement.kinds → default → warn
    relation: extraction.enforcement.relations[predicate] → default → warn
    chain:    chain.enforcement → extraction.enforcement.chains[id] → default → warn

Namespaced kinds (#2030): the classifier index emits kinds in `ns:local`
form (78/79 index kinds). A namespaced kind resolves the LOCAL name against
THE declaring pack (kindDefs / extraction.enforcement.kinds are keyed by
bare local names) — exclusively, never the cross-pack max-severity scan
(a stripped name would collide across namespaces: `issue`, `workflow`, …).
`core:<kind>` is the ONE exception: there is no `core` pack, so it folds to
its bare name and joins the cross-pack scan — a pack may declare
enforcement for a CORE kind under the bare spelling (`agent-ops` declares
`rule: retry` for the now-core `rule`, #14936), and without the fold that
declaration would be unreachable from the spelling the classifier emits.
The fold cannot mis-attribute: a bare core name is owned by exactly one
kind (#2786). Every OTHER unknown/malformed namespace degrades to warn —
never raise. Bare kinds keep the cross-pack max-severity scan below.

Dispatchers:
    warn  → structured warning + violations event (shape committed for the
            future governance app — tiered D4)
    retry → bounded re-attempt signal (the extractor's M3 loop provides the
            actual bounded retry; this seam marks the near-miss for it)
    block → NOT implemented (rejected at validation; documented, reserved)

The violations event shape (committed now — the governance app's future
data contract): ``{event: violation, code, kind|relation, pack, actor, ts}``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

VALID_LEVELS = ("warn", "retry", "block")


def resolve_enforcement(
    *,
    kind: str | None = None,
    relation: str | None = None,
    chain_id: str | None = None,
) -> str:
    """Resolve the enforcement level for a kind / relation / chain.

    Consumes ``PackManifest.enforcement_for*`` (pack_registry) — the ladder
    is no longer dead config — and falls back to ``warn`` (governance D1).
    ``block`` resolves but callers treat it as reserved (out of scope).
    """
    from tortoise.domain_loader import _get_registry

    reg = _get_registry()
    if reg is None:
        return "warn"
    # Severity ranking: warn(0) < retry(1) < block(2) — the MAX across packs
    # wins (an agent-ops `rule: retry` must not be downgraded by another
    # pack's warn default).
    _SEV = {"warn": 0, "retry": 1, "block": 2}
    # Namespaced kind (ns:local — the classifier index form, #2030):
    # resolve the LOCAL name against THE declaring pack, EXCLUSIVELY
    # (namespace-scoped like KindIndex.near_misses but stricter — no
    # any-namespace fallback: a stripped name feeding the cross-pack scan
    # would mis-attribute on collided bare names). Unknown/malformed
    # namespaces degrade to warn, never raise.
    #
    # ⛔ `core:` is the ONE exception, and it is not a namespace at all (there is no
    # `core` pack): a pack MAY declare enforcement for a CORE kind under its BARE
    # name — `agent-ops` declares `rule: retry` for the now-core `rule` (#14936,
    # owner ruling 2026-12-12) — so the `core:` index form falls through to the
    # bare cross-pack scan. Without it the declaration is unreachable from the
    # spelling the classifier actually emits (`core:rule`), i.e. declared-but-inert
    # enforcement. Every other unknown namespace keeps the #2030 hard-warn, because
    # a stripped local there could mis-attribute on a collided bare name.
    if isinstance(kind, str) and ":" in kind:
        ns, _, local = kind.rpartition(":")
        if not local:
            return "warn"  # malformed: an empty local name never resolves
        pack = reg.get_pack(ns)
        if pack is None:
            if ns != "core":
                return "warn"
            kind = local  # core kind: fold to its bare name below
        else:
            lv = pack.enforcement_for(local)
            return lv if lv in VALID_LEVELS else "warn"
    # Bare kind / relation / chain — the cross-pack max-severity scan.
    best = "warn"
    best_sev = 0
    for pack in reg.packs.values():
        if kind is not None:
            lv = pack.enforcement_for(kind)
        elif relation is not None:
            lv = pack.enforcement_for_relation(relation)
        elif chain_id is not None:
            lv = pack.enforcement_for_chain(chain_id)
        else:
            return "warn"
        if lv in VALID_LEVELS and _SEV[lv] > best_sev:
            best, best_sev = lv, _SEV[lv]
            if best == "block":
                break
    return best


def emit_violation(
    *,
    code: str,
    kind: str | None = None,
    relation: str | None = None,
    pack: str | None = None,
    actor: str | None = None,
    detail: str = "",
) -> None:
    """Emit a structured violations event (the governance app's future data
    contract). Logs a single structured line — cheap, fail-open, never raises.
    """
    event = {
        "event": "violation",
        "code": code,
        "ts": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
    }
    if kind:
        event["kind"] = kind
    if relation:
        event["relation"] = relation
    if pack:
        event["pack"] = pack
    if actor:
        event["actor"] = actor
    if detail:
        event["detail"] = detail
    log.warning("violation %s", event)


def warning_for_relation(label: str, pack: str | None = None) -> dict:
    """The structured warning shape for an undeclared relation write
    (warn-not-block — the write proceeds, the warning is returned).

    "Declared" means the CORE operator-label vocabulary (ONTOLOGY §3.9's
    ``IMPL``/``NAND`` plus §8's semantics vocabulary —
    ``pack_registry.CORE_OPERATOR_LABELS``) or a predicate an installed pack
    declares (#7551). A retired spelling keeps warning, as it must.
    """
    return {
        "code": "undeclared_relation",
        "message": f"relation predicate '{label}' is declared neither by the "
                   f"core ontology nor by any installed pack — the write "
                   f"proceeded but the edge is unconstrained (warn-not-block, "
                   f"epic #1891 governance D1)",
        "pack": pack,
    }
