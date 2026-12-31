# Archived sdk-method `approve_merge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'approve_merge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def approve_merge(self, candidate_id: str, action: str = "merge",
                      target_id: str | None = None) -> dict:
        """Review a dedup candidate — a content Point OR an entity (Object/Subject).

        ``target_id`` (#15708, owner-approved 2026-12-09) is the EXPLICIT
        survivor: it turns the verb from *"apply the pair the queue shows"* into
        *"merge these two, because a user said so"*. Optional and additive — the
        surface does not grow (0 new MCP tools, 0 new public SDK methods).

        A user-forced merge is the ONE place a merged-away spelling is preserved
        even when it looks like a generic description: the user asserted the
        equivalence, and losing the wording they merged away is the defect
        ``#14910`` names. ``filter_generic=False`` on every forced arm — the
        mechanical bounds (count, length) still apply.

        action='reject' → the candidate stays separate (reviewed=true, a
        DedupeRejected event) and is no longer surfaced by list_dedup_candidates.
        action='merge' → the "already decided" IMPL is wired now when the
        prior is DRAFT; when the prior is LIVE it is DEFERRED and wired at
        the candidate's promotion time (Variant C — promote_point wires the
        live→live link). Returns {candidate_id, action, wired,
        deferred_to_promotion, target_id}.

        **Entities (#12047)** take the same contract but a NON-DESTRUCTIVE merge
        (#783 J-2 edge case — a merge is a recorded link, never a destructive
        collapse; #2730 §6.7.3 — record the alias, do not lose the surface form):

        * ``merge`` → the survivor gains the candidate's folded name in
          ``aliases`` (so a later write of the variant resolves instead of
          minting a twin) and the candidate is stamped
          ``resolved_from``/``dedup_reviewed='merge'``. **No node is deleted and
          no edge is moved.** Returns ``{candidate_id, action, candidate_type:
          'entity', survived_id, aliases, method, similarity}``.
        * ``reject`` → ``dedup_reviewed='reject'``, ``reviewed=true``, and the
          rejected pair recorded in ``dedup_rejected_targets``; the verdict is
          journaled as an ``EntityMutated`` record (the property form #783's
          plan sanctions) — the entity branch emits NO ``DedupeRejected`` event,
          unlike the content branch above. Nothing is written onto the survivor.
          The verdict is SET-VALUED: every survivor this candidate was rejected
          against is kept (the scalar ``dedup_target_id`` is the legacy
          single-verdict fallback), so rejecting a second pair does not
          un-suppress the first. Returns the ``target_id`` it decided against.

        ⛔ The pair is RECOMPUTED (the queue is a read surface and stores no
        pair), so a merge applies to the resolver's *current* best unambiguous
        match. Two equally-good survivors REFUSE — a merge never picks one for
        the reviewer (route-then-refuse, #3590 R8).

        Idempotency is PER PAIR, not per candidate: a repeat returns
        ``already_reviewed`` without a second event when the pair it would
        decide is one already answered (or when no pair remains). ⚠️ When the
        candidate still has ANOTHER reviewable survivor, a repeat of ``reject``
        is a NEW decision against that next pair — by design, since ``reject``
        means "this candidate is not a duplicate of the pair I am shown" — so a
        caller retrying a timed-out reject can consume the next queued pair.
        The result always names the pair that stands as this candidate's
        rejection (``target_id``, falling back to the stored verdict) so the
        record is never ambiguous about what was answered.
        """
        if action not in ("merge", "reject"):
            raise ValueError(f"action must be 'merge' or 'reject', got {action!r}")
        # ── #15708: the FORCED-survivor validation, before any read ──
        # Both refusals are shape errors a caller can see without touching the
        # graph, and both would otherwise write a nonsense verdict (a reject that
        # names a survivor; a node merged into itself, which `apply_entity_merge`
        # refuses one layer down with a message about "two distinct entities" that
        # does not say which input was wrong).
        if target_id is not None and action != "merge":
            raise ValueError(
                "target_id is only valid with action='merge' — a 'reject' names a "
                "pair it refuses, not a survivor (#15708)")
        if target_id is not None and str(candidate_id) == str(target_id):
            raise ValueError(
                f"Cannot merge {candidate_id!r} into itself — a forced merge "
                "needs two distinct nodes (#15708)")
        proj = self._get_proj()
        # ── #12047: entity branch FIRST — an Object/Subject id is not a Point id.
        # ⛔ LABEL-SCOPED probes, never `MATCH (n) WHERE n.id = $id AND
        # (n:Object OR n:Subject)` (#3590 review round 5, finding 2): FalkorDB
        # indexes are label-scoped, so an unlabelled pattern can use no label's
        # `id` index and degrades to a whole-node scan — and every content/temporal
        # verdict would pay it (review F11).
        ent_rows = []
        for _label in ("Object", "Subject"):
            ent_rows = proj.g.query(
                f"MATCH (n:{_label} {{id: $id}}) RETURN labels(n), properties(n)",
                params={"id": candidate_id},
            ).result_set
            if ent_rows:
                break
        if ent_rows:
            _entity_verdict = self._approve_entity_merge(
                candidate_id, action, ent_rows[0], target_id=target_id)
            # `None` = "this id is an entity, but there is no entity verdict and it
            # is ALSO a Point" — fall through to the content branch below rather
            # than making a legitimate content verdict unreachable (review).
            if _entity_verdict is not None:
                return _entity_verdict
        rows = proj.g.query(
            "MATCH (n:Point {id:$id}) RETURN properties(n)",
            params={"id": candidate_id},
        ).result_set
        if not rows:
            raise ValueError(f"No point {candidate_id!r}")
        props = rows[0][0]
        is_temporal = bool(props.get("temporal_candidate"))
        if not (props.get("dedup_candidate") or is_temporal
                or target_id is not None):
            raise ValueError(
                f"Point {candidate_id!r} is not a dedup/temporal candidate")
        if target_id is not None and is_temporal:
            # ⛔ A temporal pair is wired at PROMOTION (the live-prior rule), and
            # a forced `target_id` would be a THIRD survivor for a decision that
            # already carries one. Refusing is better than silently ignoring one
            # of the two targets.
            raise ValueError(
                f"Point {candidate_id!r} is a temporal candidate — its pair is "
                "wired at promotion and cannot take a forced target_id "
                "(#15708); use the dedup/entity surface for a forced merge")
        if is_temporal:
            # Temporal candidates: mark reviewed; the wire/supersede happens
            # at promotion (live-prior rule — never draft→live wiring).
            # Idempotent: re-approving with the SAME action is a no-op (no
            # duplicate event — #1080 review).
            if props.get("temporal_reviewed") == action:
                return {"candidate_id": candidate_id, "action": action,
                        "candidate_type": "temporal",
                        "wired": False,
                        "deferred_to_promotion": action == "merge",
                        "target_id": props.get("temporal_target_id"),
                        "already_reviewed": True}
            proj.g.query(
                "MATCH (n:Point {id:$id}) SET n.temporal_reviewed = $a, "
                "n.reviewed = true",
                params={"id": candidate_id, "a": action},
            )
            if action == "reject":
                self._emit_event("DedupeRejected",
                                 point=self._get_point(candidate_id))
            else:
                self._emit_event("DedupeRecorded",
                                 point=self._get_point(candidate_id))
            return {"candidate_id": candidate_id, "action": action,
                    "candidate_type": "temporal",
                    "wired": False,
                    "deferred_to_promotion": action == "merge",
                    "target_id": props.get("temporal_target_id")}
        target_id = target_id or props.get("dedup_target_id")
        if action == "merge" and target_id:
            # ── #15708: the survivor must be a MERGEABLE Point ──
            # ⛔ GATED ON `target_id`, NOT on `forced` (review P2): the alias
            # write below runs on BOTH merge doors — a reviewer confirming a
            # queued dedup candidate is the same act as a forced merge — so a
            # validation that covered only the forced door left the other one
            # writing preserved wording onto an operator or a terminal claim,
            # i.e. onto a node no read surface serves.
            # A merge into an operator would make a claim into a logical
            # connective's home (an operator's slots are the belief model's
            # input), and a merge into a TERMINAL claim would park preserved
            # wording on a node every read surface already excludes — the alias
            # would exist and be unreachable, which is the defect this issue is
            # about, one door over.
            from tortoise.live import is_terminal_status as _is_terminal

            _trow = proj.g.ro_query(
                "MATCH (n:Point {id:$id}) RETURN properties(n)",
                params={"id": target_id},
            ).result_set
            if not _trow:
                raise ValueError(
                    f"No point {target_id!r} to merge {candidate_id!r} into "
                    "(#15708 target_id)")
            _tprops = _trow[0][0] or {}
            if _tprops.get("is_operator"):
                raise ValueError(
                    f"Point {target_id!r} is an OPERATOR — a claim cannot merge "
                    "into a logical connective (#15708)")
            if _is_terminal(
                    _tprops.get("status"), bool(_tprops.get("outdated")),
                    is_closed=_tprops.get("isClosed"),
                    stage_slot=_tprops.get("stage_slot")):
                raise ValueError(
                    f"Point {target_id!r} is TERMINAL "
                    f"(status={_tprops.get('status')!r}) — preserved aliases "
                    "must land on a live survivor or no read surface will see "
                    "them (#15708)")
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.dedup_reviewed = $a, n.reviewed = true",
            params={"id": candidate_id, "a": action},
        )
        wired = False
        deferred = False
        if action == "merge" and target_id:
            trow = proj.g.query(
                "MATCH (n:Point {id:$id}) RETURN n.status",
                params={"id": target_id},
            ).result_set
            target_status = (trow[0][0] if trow else None) or "live"
            if target_status == "draft":
                exists = proj.g.query(
                    "MATCH (op:Point {label:'alreadyDecided'})-[:IMPL]->"
                    "(:Point {id:$cand}), "
                    "(op)-[:IMPL]->(:Point {id:$prior}) RETURN count(op)",
                    params={"cand": candidate_id, "prior": target_id},
                ).result_set
                if not exists or exists[0][0] == 0:
                    self._create_operator(
                        "IMPL", candidate_id, [target_id],
                        label="alreadyDecided",
                        direction="unidirectional", promote_source=False)
                    wired = True
                else:
                    wired = True  # already linked — idempotent approve
            else:
                deferred = True  # wired at promotion (Variant C)
        preserved: list[str] = []
        if action == "merge" and target_id:
            # ── #15708: KEEP THE WORDING THE USER MERGED AWAY ──
            # Runs on BOTH merge doors — a forced `target_id` and a reviewer
            # confirming a queued dedup candidate are the same act (a human said
            # these two are one claim). The candidate's content and any aliases it
            # already carried move onto the survivor as searchable aliases; the
            # candidate keeps its own text (`apply_entity_merge`'s
            # non-destructive rule, `#12047`/`#783`), so lineage is preserved and
            # nothing is deleted.
            preserved = self._preserve_point_merge_alias(target_id, props)
        if action == "reject":
            self._emit_event("DedupeRejected", point=self._get_point(candidate_id))
        else:
            self._emit_event("DedupeRecorded", point=self._get_point(candidate_id))
        return {"candidate_id": candidate_id, "action": action,
                "wired": wired, "deferred_to_promotion": deferred,
                "target_id": target_id,
                **({"aliases": preserved} if preserved else {})}
