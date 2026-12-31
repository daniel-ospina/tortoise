# Archived sdk-method `check_confidence` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
# source:  tortoise/sdk.py @ 047afff6939f648ed500c70b70a9d48ac376c075
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'sdk-method'
ARCHIVED_SYMBOL = 'check_confidence'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def check_confidence(self, claim_id: str | None = None, *,
                         topic: str | None = None,
                         session: bool = False,
                         calibrate: bool = False,
                         include_provenance: bool = False,
                         limit: int | None = None,
                         require_calibration: bool | None = None,
                         # ── RECOMPUTE arm (#11609) — absorbs
                         # `tortoise_compute_confidence`, whose whole argument set
                         # is carried here so the retired door's callers migrate
                         # WITHOUT losing a parameter.
                         recompute: bool = False,
                         factors: Any = None,
                         evidence: Any = None,
                         anchors: list[str] | None = None,
                         max_hops: int | None = None,
                         rel_filter: str | None = None,
                         direction: str | None = None,
                         recency_decay: float | None = None,
                         # ── RECALL arm (#11609) — absorbs `tortoise_recall`'s
                         # `state`/`custom` intent (see ``mode`` below).
                         recall: bool = False,
                         mode: str | None = None,
                         query: str | None = None,
                         kind: str | None = None,
                         include_superseded: bool | None = None,
                         min_confidence: float | None = None,
                         relevance_exp: float | None = None,
                         confidence_exp: float | None = None,
                         centrality_weight: float | None = None) -> Any:
        """How confident the graph is — the confidence view, AND its two writers.

        The container answers with the confidence VIEW by default. ⚠️ It is NOT
        write-free: the ``claim_id`` arm reaches :meth:`get_confidence`, whose
        lazy-consistency path dreams a DIRTY root (``self.dream(dirty_only=True,
        …)``) — a write that PRE-DATES this container and is unchanged by it,
        which is also why the MCP door for this row is tiered ``maintenance``
        rather than ``read``. ``recompute=True`` writes too, by definition.

        Dispatch is by argument, as `docs/product/bridge-table.md` Part A
        records for this target — and the last two arms are the ones that let
        `tortoise_compute_confidence` and `tortoise_recall` retire (#11609):

          claim_id= — one claim's EP posterior ``{mean, variance, alpha, beta}``;
              ``include_provenance=True`` adds the chain behind it.
          topic= — the dated belief chain for a topic, oldest window first.
          session=True — what happened last session, including its confidence
              changes.
          calibrate=True — the graph-wide calibration audit, per point.
          (no selector) — the graph-wide calibration audit, which is the answer
              to "how confident is this graph" rather than "how confident is
              this claim".
          recompute=True — RE-DERIVE the posterior by EP belief propagation over
              the dirty subgraph (or over ``factors=`` / ``anchors=``), i.e.
              :meth:`compute_confidence`. This is the arm
              `tortoise_compute_confidence` retires into; every argument that door
              took is a parameter here (``factors``, ``evidence``, ``anchors``,
              ``max_hops``, ``rel_filter``, ``direction``,
              ``require_calibration``), plus ``recency_decay`` from the SDK verb.
          recall=True — EPISTEMIC RECALL: what is true and high-confidence right
              now, re-ranked by the multiplicative confidence gate. This is the
              arm `tortoise_recall` retires into. ``mode`` selects the
              ``state``/``custom`` intent; the OTHER two intents (`gaps`,
              `subgraph`) are NOT absorbed here — they are graph-structure reads
              rather than confidence reads, and the SDK already exposes them
              directly as :meth:`recall_gaps` / :meth:`recall_subgraph`, which
              the refusal below names.

        ⛔ ONE arm per call. Neither NEW selector may be combined with another arm
        and the two may not be combined with each other: a call naming two is
        REFUSED rather than partly answered — the contract :meth:`update_knowledge`
        states for its arms. The LEGACY precedence (``claim_id`` beating ``topic``,
        ``session`` beating ``calibrate``) is deliberately untouched: a caller
        relying on it keeps its exact behaviour, while a caller reaching for a
        NEW arm cannot silently receive an old one.

        ``limit`` is resolved PER ARM, never by a shared default: the ``topic``
        arm keeps its historical 50, the recall arm keeps ``recall_state``'s 10.
        A single default here would have WIDENED every migrating recall caller's
        answer by 5x with no error (the failure class the door-retirement suite
        guards for `days`/`limit`).

        ``require_calibration`` is resolved PER ARM: the ``recompute=True`` arm sends
        ``None`` through to :meth:`compute_confidence`, which keeps the retired
        ``tortoise_compute_confidence``'s fail-closed default (#344) — a migrating
        caller keeps exactly what it had — while the legacy arms pass ``None`` to the
        EP read, which resolves it through ``_ep_require_calibration_default()`` (the
        #1157 knob). Same parameter, two postures, because the doors it came from had
        two.
        """
        armed = [name for name, on in (("recompute", recompute),
                                       ("recall", recall)) if on]
        if len(armed) > 1:
            raise ValueError(
                "check_confidence: ONE arm per call — this call names "
                f"{', '.join(sorted(armed))}. They answer different questions "
                "(a re-derived posterior, an epistemic recall), so a combined "
                "call would return one of them and drop the other with no "
                "error. Send them as separate calls.")
        legacy = [name for name, on in (("claim_id", bool(claim_id)),
                                        ("topic", bool(topic)),
                                        ("session", session),
                                        ("calibrate", calibrate)) if on]
        if armed and legacy:
            raise ValueError(
                f"check_confidence: {armed[0]}=True cannot be combined with "
                f"{', '.join(legacy)}. {armed[0]}=True selects its own arm — a "
                "call naming both would answer one of them and drop the other "
                "with no error. Send them as separate calls.")
        if not armed:
            # ⛔ An arm-only argument NAMES its arm. Every arm-only parameter is
            # `None`-defaulted so "supplied" is knowable; without this refusal a
            # caller who copied `query=`/`factors=`/`min_confidence=` off the
            # retired door's pointer but dropped the arm flag would receive the
            # graph-wide calibration audit and read it as a successful migration.
            recompute_named = sorted(n for n, v in {
                "factors": factors, "evidence": evidence, "anchors": anchors,
                "max_hops": max_hops, "rel_filter": rel_filter,
                "direction": direction, "recency_decay": recency_decay,
            }.items() if v is not None)
            recall_named = sorted(n for n, v in {
                "mode": mode, "query": query, "kind": kind,
                "include_superseded": include_superseded,
                "min_confidence": min_confidence,
                "relevance_exp": relevance_exp,
                "confidence_exp": confidence_exp,
                "centrality_weight": centrality_weight,
            }.items() if v is not None)
            if recompute_named or recall_named:
                parts, add = [], []
                if recompute_named:
                    parts.append(f"recompute arm: {', '.join(recompute_named)}")
                    add.append("recompute=True")
                if recall_named:
                    parts.append(f"recall arm: {', '.join(recall_named)}")
                    add.append("recall=True")
                raise ValueError(
                    "check_confidence: this call names arm-specific "
                    f"argument(s) belonging to the {'; '.join(parts)} — but "
                    "names NO arm. Without the arm it answers the graph-wide "
                    "calibration audit and these arguments are DROPPED with no "
                    f"error. Add {' and/or '.join(add)}, or drop the arguments.")
        else:
            # ⛔ The OTHER arm's arguments are refused too: `recall=True, factors=[…]`
            # must not be served with `factors` dropped (the same shape, one level down).
            off = (sorted(n for n, v in {
                "mode": mode, "query": query, "kind": kind,
                "include_superseded": include_superseded,
                "min_confidence": min_confidence,
                "relevance_exp": relevance_exp,
                "confidence_exp": confidence_exp,
                "centrality_weight": centrality_weight,
            }.items() if v is not None)
                if armed[0] == "recompute"
                else sorted(n for n, v in {
                    "factors": factors, "evidence": evidence, "anchors": anchors,
                    "max_hops": max_hops, "rel_filter": rel_filter,
                    "direction": direction, "recency_decay": recency_decay,
                }.items() if v is not None))
            if off:
                other = "recall" if armed[0] == "recompute" else "recompute"
                raise ValueError(
                    f"check_confidence: {armed[0]}=True but this call also names "
                    f"{other}-arm argument(s): {', '.join(off)}. This call answers "
                    f"the {armed[0]} arm and would DROP them with no error — send "
                    f"the {other} call separately.")
        if recompute:
            return self._compute_confidence(
                factors, evidence, anchors=anchors,
                max_hops=1 if max_hops is None else max_hops,
                rel_filter="IMPL|NAND" if rel_filter is None else rel_filter,
                direction="both" if direction is None else direction,
                require_calibration=require_calibration,
                recency_decay=recency_decay)
        if recall:
            mode = "state" if mode is None else mode
            if mode not in ("state", "custom"):
                raise ValueError(
                    f"check_confidence(recall=True) has no {mode!r} arm — it "
                    "absorbs the `state` intent (and `custom`, which is the same "
                    "state machinery with no preset tuning). `gaps` and "
                    "`subgraph` are graph-structure reads, not confidence "
                    "reads: call recall_gaps(...) / recall_subgraph(...) "
                    "directly on this SDK.")
            # `state` and `custom` differ only in whether the PRESET is applied,
            # and `recall_state`'s own signature defaults ARE that preset
            # (1.0 / 1.0 / 0.10) — so passing the resolved value through is the
            # same call for both, with `custom` simply never overriding it.
            return self._recall_state(
                query, kind=kind,
                limit=10 if limit is None else limit,
                include_superseded=(False if include_superseded is None
                                   else include_superseded),
                min_confidence=(0.0 if min_confidence is None
                                else min_confidence),
                relevance_exp=(RECALL_STATE_PRESET["relevance_exp"]
                               if relevance_exp is None else relevance_exp),
                confidence_exp=(RECALL_STATE_PRESET["confidence_exp"]
                                if confidence_exp is None else confidence_exp),
                centrality_weight=(RECALL_STATE_PRESET["centrality_weight"]
                                   if centrality_weight is None
                                   else centrality_weight))
        if claim_id:
            from .ep_visibility import is_id_visible, resolve_visible_ids

            _vis = resolve_visible_ids()
            if _vis is not None and not is_id_visible(claim_id, _vis):
                _not_found = {"error": f"Point {claim_id} not found"}
                if not include_provenance:
                    return _not_found
                return {
                    "confidence": _not_found,
                    "provenance": _not_found,
                }
            view = self._get_confidence(
                claim_id, require_calibration=require_calibration)
            if not include_provenance:
                return view
            return {
                "confidence": view,
                "provenance": self._provenance(claim_id),
            }
        if topic:
            return self._belief_timeline(
                topic, limit=50 if limit is None else limit)
        if session:
            return self._session_context()
        # calibrate=True, and the no-selector default: the graph-wide view.
        return self._calibrate_summary()
