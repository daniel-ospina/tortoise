# Archived mcp-tool `tortoise_supersede` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  removed by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break with actionable replacement error, archived for recoverability
# source:  tortoise/tool_registry.py @ 385aa763e7e730313026041fc4dfc3ead9943d4e
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_supersede'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_supersede",
        id="surface.supersede",
        description="Atomically replace a node with its successor. The arm follows the OLD "
                    "node's label: a Point gets a full supersede — CORRECTS edge + outdated "
                    "flag + every edge moved to the new node; an Object/Subject gets the "
                    "family supersede — status='superseded' + supersededBy (the successor's "
                    "NAME) + supersededAt, with no edge transfer. transfer_edges=None "
                    "(default, not supplied) takes that label-driven arm; True/False are "
                    "POINT-ONLY and are REFUSED on an Object/Subject rather than silently "
                    "dropped. dry_run=True previews with the same arm and the same "
                    "FAMILY-ARM checks, writing nothing — not refusal parity on the hybrid "
                    ":Object:Event / :Subject:Event / :Object:Source / :Subject:Source "
                    "shapes (fail-closed; tortoise#13114).",
        risk="destructive",
        http_policy=True,
        sdk_method="supersede_knowledge",  # #11609 lane B: retired into the container
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_supersede(old_id: str, new_id: str, transfer_edges: bool | None = None,
                       dry_run: bool = False) -> dict:
    """Replace a node with a successor, keeping the history — the arm follows the OLD node's label.

    A Point gets the full supersede: CORRECTS edge + outdated flag + edge transfer.
    An Object/Subject gets the family supersede: status + successor NAME + instant,
    with no edge transfer.

    transfer_edges=None (default, NOT SUPPLIED): the SDK picks the arm by the
    OLD node's label. transfer_edges=True: full supersede — all edges move from
    old to new. transfer_edges=False: invalidate behavior — mark old outdated
    with a CORRECTS edge only (no edge transfer). Both explicit values are
    POINT-ONLY and are REFUSED on an Object/Subject. Absorbs tortoise_invalidate.
    Returns {invalidated, id, corrected_by} (+ edges_transferred when the
    supersede arm ran) for a Point, {superseded, id, label, superseded_by,
    superseded_at} for an Object/Subject.

    ⛔ The default is `None`, not `True` (#12914 review P3 + re-review finding 2):
    passing `True` is a CALLER CHOICE the Object/Subject arm cannot honour, so it
    is REFUSED there rather than silently dropped — and this container must not
    manufacture that choice on the caller's behalf by defaulting to it. It passes
    the value through UNCHANGED; the SDK owns the one dispatch rule.

    dry_run=True previews what would change — the same arm and the same FAMILY-ARM
    checks, nothing written — and reports the node count the write would touch.
    ⛔ It is NOT refusal parity with the write on every shape: the write continues
    into `update_knowledge` -> `_update_entity`, whose label-surface guards an
    `:Event` row and a `:Source` row fail, and the preview does not run those. On
    the hybrid shapes `:Object:Event` / `:Subject:Event` / `:Object:Source` /
    `:Subject:Source` the preview says "would supersede" and the write refuses
    (fail-closed, nothing written; tortoise#13114). dry_run=False (default)
    applies the supersede.
    """
    if dry_run:
        return _safe(_preview_supersede, _get_org_sdk(),
                     old_id, new_id, transfer_edges)
    res = _safe(_quota_gated(_get_org_sdk().supersede_knowledge, "points",
                             truth_carried=True),
                old_id, new_id, transfer_edges=transfer_edges)
    if isinstance(res, dict) and not res.get("error"):
        try:
            from tortoise import sense_making
            from tortoise.ep_visibility import current_ep_visibility_scope, is_id_visible

            target_id = str(res.get("id") or res.get("old_id") or old_id)
            vis_set = current_ep_visibility_scope()
            if vis_set is None or (
                is_id_visible(target_id, vis_set) and is_id_visible(str(new_id), vis_set)
            ):
                org_id = _current_org_id.get()
                graph_id = _current_graph_id.get()
                hosted = bool(org_id and org_id != SELFHOST_ORG_ID)
                ws_url = sense_making.build_workspace_url(
                    "entity",
                    target_id,
                    graph_id=graph_id,
                    drawer="supersession",
                    hosted=hosted,
                )
                if ws_url:
                    res = {**res, "workspace_url": ws_url}
        except Exception:
            pass
    return res

# ── verbatim from tortoise/mcp_server.py ──

def _preview_family_supersede(sdk, label: str, old_id: str, new_id: str) -> dict:
    """Preview the `:Object`/`:Subject` arm of `tortoise_supersede` (#12914).

    The guards are NOT restated here: this calls ``_supersede_entity(dry_run=True)``,
    which runs every FAMILY-ARM check — same family, not self, source not already
    terminal, successor current + named + unambiguous, no stranded sibling label —
    and skips only the write. A preview that restated them would be the second
    source of truth this lane exists to remove, and a preview that restated them
    WRONG is exactly what the round-3 finding measured (it refused a supersede the
    write accepted).

    ⛔ RESIDUAL (#12914 round-4 P1, filed not fixed): the family WRITE continues
    into ``update_knowledge`` -> ``_update_entity``, whose label-surface guards
    (``refuse_event_lifecycle_state`` on an ``:Event`` row, the ``:Source``
    closed-surface refusal) are NOT part of ``_supersede_entity``'s own checks. On
    the HYBRID shapes ``:Object:Event`` / ``:Subject:Event`` / ``:Object:Source`` /
    ``:Subject:Source`` this preview therefore answers `would supersede` and the
    write refuses. Fail-closed (nothing is written), single-label rows unaffected.

    ``superseded_at`` is the instant the write WOULD stamp; the real write mints its
    own, so a caller must not reserve this value.
    """
    out = sdk._supersede_entity(label, old_id, new_id, dry_run=True)
    return _preview_result(
        "tortoise_supersede", f"family supersede ({label}: status + successor name)",
        found=True, superseded=True, label=label,
        target={"id": old_id, "superseded_by": out["superseded_by"]},
        # ⛔ NOT a hardcoded 1 (#12914 round-4 P2): the family write is a bare
        # `MATCH (n:<label> {id:$id}) SET n += $props`, which binds EVERY row the
        # id names — the same fan-out the Point preview above mirrors instead of
        # hardcoding. Measured on the round-4 head: two `:Object` rows sharing one
        # id, preview said `nodes_affected: 1`, and the write terminalized BOTH.
        nodes_affected=out["rows"], edges_removed=0, edges_added=0,
        superseded_at=out["superseded_at"],
    )

# ── verbatim from tortoise/mcp_server.py ──

def _preview_supersede(sdk, old_id: str, new_id: str,
                       transfer_edges: bool | None = None) -> dict:
    """Preview `tortoise_supersede`.

    ⛔ THE ARM IS CHOSEN BY THE OLD NODE'S LABEL, EXACTLY AS THE WRITE CHOOSES IT
    (#12914 round-3 finding 2). An `:Object`/`:Subject` takes
    `_preview_family_supersede`; a `:Point` takes the edge walk below. Before this
    the preview was Point-only, so `dry_run=True` refused — with the Point doors'
    `No point <id>` — the very family supersede the write accepts, and the `dry_run`
    contract two functions up ("it runs the same guards, so a rejected input is
    rejected in the preview too") was false in the OTHER direction.

    `transfer_edges=None` (the not-supplied default) is the only value that takes
    either arm; every supplied value keeps its meaning — `False` is the invalidate
    behaviour and reuses that preview, and on a family node anything else is
    REFUSED through the write's own helper rather than restated here.

    On a `:Point`, `transfer_edges=True` enumerates the edges the writer repoints,
    leg by leg:
      * 2a operator -> old, EXCEPT `alreadyDecided` (kept on the dead prior).
        The writer MERGEs (idx-keyed; an idx-less edge merges on the bare
        pattern — #6180): a pre-existing edge at the successor is
        a no-op rather than a second parallel edge, while the two rows
        `create_operator(op, old, [old])` mints (idx 0 and idx 1) stay distinct;
      * 2a-INPUT `(old)-[:INPUT]->(op)` mirrors, ALSO MERGE-backed (#6180). The
        writer transfers each mirror with its operator's support source so the
        successor's why/support chain resolves; they are removed from old and
        created at the successor, but are NOT part of
        `edges_transferred_from_old` (the writer's own counter excludes them);
      * 2a-DIRECT operator-less IMPL/NAND incident to old, excluding operator
        targets. The writer MERGEs, so rows to the same target collapse;
      * 2b the structural rels in `SUPERSEDE_STRUCTURAL_RELS` (imported from
        the writer — sdk.py's own named constant), also MERGEs.
    An edge whose far endpoint IS the successor is delete-only (no phantom
    self-edge) — reported under `edges_dropped`.

    `edges_transferred_from_old` is the writer's own old-side count — on any
    graph with no direct IMPL/NAND self-loop at `old` it equals the number the
    writer reports as `edges_transferred`, and a differential test pins the two
    together there. It is NOT equal when BOTH of two conditions hold: `old`
    carries a direct IMPL/NAND self-loop of type `T`, AND no edge
    `(new)-[r:T]->(old)` of that SAME type already exists. Then the writer is the
    one that over-counts: its out-pass repoints `(old)-[r:T]->(old)` to
    `(new)->(old)` and MERGEs that edge into existence — and the MERGE is typed
    by `rtype`, the self-loop's OWN type (`sdk.py`, `MERGE (new)-[nr:{rtype}]->(t)`) —
    and its in-pass then matches the freshly created edge and delete-onlys it,
    booking one removed edge twice — while this preview dedups the two matches
    and counts the edge ONCE. The TYPE matters: only a same-type edge suppresses
    the divergence, because only a same-type edge collapses that MERGE. Measured
    across all six states (self-loop type x pre-existing edge):

        no pre-existing edge   preview 2  writer 3  DIFFER
        same type              preview 3  writer 3  agree — the MERGE collapses onto
                                                     it and the in-pass delete-onlys
                                                     that pre-existing edge, which this
                                                     preview also counts, under
                                                     `edges_dropped`
        opposite type          preview 3  writer 4  DIFFER — nothing to collapse onto,
                                                     so the out-pass still creates

    Each condition has its own test. This
    value is the accurate one; the self-loop is reported under `edges_dropped`
    with the reason "self-loop on the old node". It counts every PRIMARY row
    the write removes from old, INCLUDING the delete-only rows (`edges_dropped`:
    a self-loop, or a far endpoint that is the successor / carries none of the
    four epistemic labels) that the writer also books as "transferred" while
    creating nothing. The 2a-INPUT
    mirrors are removed from old but excluded from this count (and from
    `edges_transferred`), because the writer's own counter excludes them.
    It is therefore NOT "the edges that arrive at the successor": those are
    `edges_created_at_new` + `edges_already_present_at_new`.
    `edges_remaining_at_old` is the complementary count — the edges incident to
    old that the write neither repoints nor removes (e.g. `related`, `TAGGED`,
    `aboutSource`, an inbound `CORRECTS`, an `alreadyDecided` operator edge via
    `edges_kept_attached`). Without it a caller cannot read the residual blast
    radius from any field. The `CORRECTS` edge the write ADDS is not included
    (it does not exist yet) — see `corrects_edge`.
    `edges_created_at_new` is the NET-NEW edge count the write creates at the
    successor (MERGE destinations already present are excluded), and
    `edges_already_present_at_new` names those no-ops; both are multiplied by
    `successor_nodes` when a duplicate successor id fans the writer out.
    """
    # ⛔ THE FAMILY ARM IS DECIDED FIRST, BEFORE THE INVALIDATE SHORTCUT (#12914
    # round-3 finding 2). `_preview_invalidate` is a POINT writer, so routing a
    # family node through it answers a Point refusal (`No point <id>`) for an
    # Object the write accepts. The label read is the SAME one the write dispatches
    # on (`_supersession_label`, Point wins a #3311 hybrid tie), and the keyword
    # refusal is the write's OWN helper — never a restatement of its message.
    label = sdk._supersession_label(old_id)
    if label in ("Object", "Subject"):
        sdk._refuse_family_transfer_edges(label, old_id, transfer_edges)
        return _preview_family_supersede(sdk, label, old_id, new_id)
    if transfer_edges is not None and not transfer_edges:
        out = _preview_invalidate(sdk, old_id, new_id)
        out["tool"] = "tortoise_supersede"
        out["would"] = "invalidate (transfer_edges=false)"
        out["transfer_edges"] = False
        return out
    if old_id == new_id:
        raise ValueError("supersede_point: old_id and new_id must differ")
    sdk._assert_lifecycle_guard(old_id, method="supersession", role="source")
    sdk._assert_lifecycle_guard(new_id, method="supersession", role="target")
    proj = sdk._get_proj()
    from tortoise.security import validate_rel_type
    created: list[dict] = []   # net-new 2a operator edges only (that leg is MERGE-backed;
                              # 2a-INPUT net-new lives in `mirror_created`, the
                              # 2a-DIRECT/2b legs in `merged` until split below)
    merged: list[tuple] = []   # (merge_key, edge) — MERGE-backed legs
    dropped: list[dict] = []
    kept: list[dict] = []
    # Edges already present at the successor — a MERGE on them is a no-op, so
    # they are NOT net-new. `mirror_*` are the 2a-INPUT leg's (#6180); they
    # are counted in `edges_created_at_new`/`edges` but NOT in
    # `edges_transferred_from_old`, which mirrors the writer's own primary-edge
    # counter (INPUT mirrors ride along uncounted — see sdk.supersede_point).
    typed_present: list[dict] = []
    mirror_created: list[dict] = []
    mirror_present: list[dict] = []
    # INTERNAL ids of every edge the write removes from old (repointed OR
    # delete-only). Set-keyed so an edge matched by two passes is handled once;
    # `edges_remaining_at_old` is the incident count minus this set.
    handled_old_edge_ids: set = set()

    # Pre-existing operator edges/INPUT mirrors at the successor, keyed on the
    # operator's LOGICAL id — the writer's 2a/2a-INPUT MERGEs are per-operator
    # (the typed edge, idx-keyed, plus the reverse INPUT mirror), so one
    # operator's existing edge must not mark another operator's as present.
    # `idx` rides the key (the writer's MERGE pattern carries it), so the two
    # edges `create_operator(op, old, [old])` mints (idx 0 and idx 1) stay
    # distinct.
    pre_op_out = {(r[0], r[1], r[2]) for r in proj.g.query(
        "MATCH (op:Point {is_operator:true})-[r]->(new:Point {id:$n}) "
        "RETURN op.id, type(r), r.idx",
        params={"n": new_id}).result_set}
    pre_op_in = {(r[0], r[1]) for r in proj.g.query(
        "MATCH (new:Point {id:$n})-[r:INPUT]->(op:Point {is_operator:true}) "
        "RETURN op.id, r.idx",
        params={"n": new_id}).result_set}
    # #6180 null-idx class: the writer MERGEs an idx-less edge on the BARE
    # pattern, which matches a same-type edge at ANY idx — so a null-idx row is
    # "already present" when the successor carries that operator edge at all.
    pre_op_out_any = {(a, b) for (a, b, _idx) in pre_op_out}
    pre_op_in_any = {a for (a, _idx) in pre_op_in}

    # #14894: operators the writer will NOT re-point because moving old→new
    # would leave new_id occupying more than one slot (a collapsed two-sided
    # relation). Their edges stay on the superseded prior as provenance.
    _cand_rows = proj.g.query(
        "MATCH (op:Point)-[r]-(old:Point {id:$old_id}) "
        "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
        "RETURN DISTINCT op.id",
        params={"old_id": old_id},
    ).result_set
    _cand_ops = {row[0] for row in _cand_rows if isinstance(row[0], str)}
    _slot_rows = proj.g.query(
        "MATCH (op:Point) WHERE op.id IN $op_ids "
        "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
        "WITH op "
        "MATCH (op)-[r]-(p) "
        "WHERE (p.id = $old_id OR p.id = $new_id) "
        "AND type(r) IN ['IMPL','NAND','hasPart','coherence','INPUT'] "
        "RETURN op.id, p.id, r.idx, type(r)",
        params={"op_ids": sorted(_cand_ops), "old_id": old_id,
                "new_id": new_id},
    ).result_set if _cand_ops else []
    _slots: dict = {}
    _typed_pairs: set[tuple[str, str]] = set()
    for _op_id, _pid, _idx, _rtype in _slot_rows:
        _slots.setdefault(_op_id, {}).setdefault(_pid, set()).add(_idx)
        if _rtype != "INPUT":
            _typed_pairs.add((_op_id, _pid))

    def _would_collapse(_op_id: str, _by_node: dict) -> bool:
        _new_idxs = _by_node.get(new_id, set())
        if not _new_idxs:
            return False
        if ((_op_id, old_id) not in _typed_pairs
                and (_op_id, new_id) not in _typed_pairs):
            return False
        _union = _by_node.get(old_id, set()) | _new_idxs
        return (0 in _union
                and any(_i is not None and _i != 0 for _i in _union))
    collapsed_ops = {
        _op_id for _op_id, _by_node in _slots.items()
        if _would_collapse(_op_id, _by_node)
    }

    # 2a — operator edges. The writer validates every relationship type BEFORE
    # any mutation (a raw/imported undeclared type is an injection primitive),
    # so the preview validates too. The writer MERGEs (idx-keyed), so an edge
    # the successor already carries is a no-op rather than a net-new one.
    for op_id, rtype, idx, op_label, op_rid in proj.g.query(
        "MATCH (op:Point {is_operator:true})-[r]->(o:Point {id:$old}) "
        "RETURN op.id, type(r), r.idx, op.label, ID(r)",
        params={"old": old_id},
    ).result_set:
        validate_rel_type(rtype)
        if op_label == "alreadyDecided":
            kept.append({"type": rtype, "from": op_id, "to": old_id,
                         "reason": "alreadyDecided stays on the superseded prior"})
        elif op_id in collapsed_ops:
            kept.append({"type": rtype, "from": op_id, "to": old_id,
                         "reason": "re-pointing would collapse a two-sided "
                                   "relation onto one endpoint — stays on the "
                                   "superseded prior as provenance"})
        else:
            edge = {"type": rtype, "from": op_id, "to": new_id}
            present = ((op_id, rtype) in pre_op_out_any if idx is None
                       else (op_id, rtype, idx) in pre_op_out)
            (typed_present if present else created).append(edge)
            handled_old_edge_ids.add(op_rid)

    # 2a-INPUT (#6180) — the writer transfers the operator's reverse INPUT
    # mirror with its typed edge (`(support)-[:INPUT]->(operator)` is the
    # support source why.py reads). MERGE, so a mirror already at the successor
    # is a no-op. alreadyDecided operators keep their INPUT on the dead prior,
    # mirroring 2a.
    for op_id, idx, op_label, op_rid in proj.g.query(
        "MATCH (o:Point {id:$old})-[r:INPUT]->(op:Point {is_operator:true}) "
        "RETURN op.id, r.idx, op.label, ID(r)",
        params={"old": old_id},
    ).result_set:
        if op_label == "alreadyDecided":
            # #6180: the retained mirror must be VISIBLE in the kept set, like
            # 2a's typed branch — the writer keeps it on the dead prior, and a
            # caller enumerating edges + edges_kept_attached otherwise cannot
            # see it at all (only edges_remaining_at_old reflects it).
            kept.append({"type": "INPUT", "from": old_id, "to": op_id,
                         "reason": "alreadyDecided keeps its INPUT on the "
                                   "superseded prior"})
            continue
        if op_id in collapsed_ops:
            kept.append({"type": "INPUT", "from": old_id, "to": op_id,
                         "reason": "re-pointing would collapse a two-sided "
                                   "relation onto one endpoint — stays on the "
                                   "superseded prior as provenance"})
            continue
        edge = {"type": "INPUT", "from": new_id, "to": op_id}
        present = (op_id in pre_op_in_any if idx is None
                   else (op_id, idx) in pre_op_in)
        (mirror_present if present else mirror_created).append(edge)
        handled_old_edge_ids.add(op_rid)

    # #4021 parity — a window whose resolved END precedes the predecessor's own
    # validFrom is refused by the writer before it mutates anything, so the
    # preview must refuse it too (a `dry_run` that reports success on a write
    # that will raise is the fail-open direction of the same defect).
    # Placed AFTER the 2a loop and BEFORE `succ_rows`: the writer validates
    # every relationship type before its window guard, so an undeclared rel
    # type must win in BOTH. Own query: `succ_rows` returns ID(n) only, kept
    # separate from the window query above because its `[0]` indexing is used
    # by the passes below.
    win_rows = proj.g.query(
        "MATCH (o:Point {id:$old}), (n:Point {id:$new}) "
        "RETURN o.validFrom, n.validFrom, n.createdAt",
        params={"old": old_id, "new": new_id},
    ).result_set
    if win_rows:
        _supersede_window_end(
            old_id=old_id, new_id=new_id,
            # EVERY node carrying the id — the writer stamps them all, so a
            # first-row-only read would preview success on a write the
            # writer refuses (the fail-open direction of this same defect).
            old_vfs=[r[0] for r in win_rows],
            valid_from=None,  # the MCP surface exposes no valid_from kwarg
            stored_vf=win_rows[0][1],
            successor_created_at=win_rows[0][2],
            now=_now_iso(),   # the writer's clock, not a new one
        )
    succ_rows = proj.g.query("MATCH (n:Point {id:$id}) RETURN ID(n)",
                            params={"id": new_id}).result_set
    # 2b's self-edge guard mirrors the writer EXACTLY: the writer compares the
    # structural target against EVERY successor node (#7822) — point ids are
    # not unique, so the writer's MERGE binds every node carrying `new_id` and
    # a scalar read protected only the server's first row, minting the phantom
    # self-edge at the LATER successor nodes. `succ_count` models the writer's
    # MATCH fan-out.
    succ_internals = {r[0] for r in succ_rows}
    succ_count = max(len(succ_rows), 1)
    # Pre-existing edges at the successor: the MERGE-backed legs collapse into
    # an edge that is already there, so it is NOT net-new ("edges that would
    # transfer" must not claim a delta the write will not make). SDK-reachable
    # input: `new` already carrying an edge to the same destination.
    pre_out = {(r[0], r[1]) for r in proj.g.query(
        "MATCH (new:Point {id:$n})-[r]->(t) RETURN type(r), ID(t)",
        params={"n": new_id}).result_set}
    pre_in = {(r[0], r[1]) for r in proj.g.query(
        "MATCH (t)-[r]->(new:Point {id:$n}) RETURN type(r), ID(t)",
        params={"n": new_id}).result_set}

    # 2a-DIRECT — operator-less IMPL/NAND, both directions. The writer's
    # exclusion set is built from the far LOGICAL ids (a far node sharing an
    # operator's id is excluded even if it is not itself an operator). Its
    # repoint MERGE anchors on the label that ACTUALLY resolved each endpoint
    # (#8622 / #7902): a direct IMPL/NAND may connect ANY two of
    # :Point/:Subject/:Object/:Event (owner ruling #7813), so a far endpoint
    # carrying any of the four is transferred to the successor. Only a far
    # endpoint with NONE of them is a genuine delete-only — the writer's
    # transfer needs a label to anchor on, cannot match, and the delete-leg
    # removes the old edge.
    seen_direct: set = set()
    for direction in ("out", "in"):
        if direction == "out":
            dq = ("MATCH (o:Point {id:$old})-[r:IMPL|NAND]->(t) "
                  "RETURN type(r), t.id, ID(t), labels(t), ID(r)")
        else:
            dq = ("MATCH (t)-[r:IMPL|NAND]->(o:Point {id:$old}) "
                  "RETURN type(r), t.id, ID(t), labels(t), ID(r)")
        direct_rows = proj.g.query(dq, params={"old": old_id}).result_set
        far_ids = [row[1] for row in direct_rows]
        op_ids = {r[0] for r in proj.g.query(
            "MATCH (p:Point) WHERE p.id IN $ids "
            "AND coalesce(p.is_operator,false) = true RETURN p.id",
            params={"ids": far_ids}).result_set} if far_ids else set()
        for rtype, tid, t_internal, t_labels, rid in direct_rows:
            if rid in seen_direct:
                continue  # a self-loop is matched by BOTH passes
            seen_direct.add(rid)
            if tid in op_ids:
                continue  # operator target — owned by 2a, never repointed
            handled_old_edge_ids.add(rid)
            if tid == old_id:
                dropped.append({"type": rtype, "other": tid,
                                "reason": "self-loop on the old node — its repoint is "
                                          "undone by the writer's in-pass delete-only"})
            elif tid == new_id:
                dropped.append({"type": rtype, "other": tid,
                                "reason": "far endpoint IS the successor — delete-only"})
            elif not (set(t_labels or ()) & set(EPISTEMIC_LABELS)):
                # #8622: the writer transferred this edge before #8622 only
                # when the far endpoint was a :Point. It now resolves the
                # label that carries the endpoint and transfers it — so a
                # non-Point epistemic endpoint is NOT a drop. What remains
                # delete-only is an endpoint carrying none of the four
                # (a raw/legacy edge the write path itself refuses): the
                # repoint has no label to anchor on, so nothing is created.
                dropped.append({"type": rtype, "other": tid,
                                "reason": "far endpoint carries none of "
                                          ":Point/:Subject/:Object/:Event — the "
                                          "repoint MERGE cannot match (old edge "
                                          "removed)"})
            else:
                merged.append((
                    (rtype, direction, t_internal),
                    {"type": rtype,
                     "from": new_id if direction == "out" else tid,
                     "to": tid if direction == "out" else new_id},
                ))

    # 2b — structural rels (the writer's own constant — never a local copy).
    for rel in SUPERSEDE_STRUCTURAL_RELS:
        for rtype, tid, t_internal, rid in proj.g.query(
            f"MATCH (o:Point {{id:$old}})-[r:{rel}]->(t) "
            "RETURN type(r), coalesce(t.id,t.eventId,t.name,t.url), ID(t), ID(r)",
            params={"old": old_id},
        ).result_set:
            handled_old_edge_ids.add(rid)
            if t_internal in succ_internals:
                dropped.append({"type": rtype, "other": tid or new_id,
                                "reason": "far endpoint IS the successor — delete-only"})
            else:
                merged.append(((rtype, "out", t_internal),
                               {"type": rtype, "from": new_id, "to": tid}))

    # Collapse ONLY the MERGE-backed legs, keyed on the far node's INTERNAL id
    # (the writer MERGEs by node identity, not by logical id).
    seen: set = set()
    merged_final: list[tuple] = []
    for key, edge in merged:
        if key in seen:
            continue
        seen.add(key)
        merged_final.append((key, edge))
    # A MERGE destination that already exists at the successor is a no-op.
    created_edges: list[dict] = list(created) + mirror_created
    already_present: list[dict] = list(typed_present) + mirror_present
    for (rtype, direction, t_internal), edge in merged_final:
        present = ((rtype, t_internal) in pre_out if direction == "out"
                   else (rtype, t_internal) in pre_in)
        (already_present if present else created_edges).append(edge)
    # Primary-edge old-side count, mirroring the writer's own
    # `edges_transferred`. The 2a-INPUT mirrors are removed from old (they ride
    # `handled_old_edge_ids` below) but are NOT counted here — the writer does
    # not count them either (see sdk.supersede_point).
    removed_raw = (len(created) + len(typed_present)
                   + len(merged) + len(dropped))
    # The writer's status write is a bare `MATCH (n:Point {id:$id}) SET …` — it
    # binds EVERY matching node (no cardinality guard), which is exactly what
    # `_preview_invalidate` already counts as `n_old`. Mirror it instead of
    # hardcoding 1.
    n_old = proj.g.query("MATCH (n:Point {id:$old}) RETURN count(n)",
                         params={"old": old_id}).result_set[0][0]
    # Every edge still incident to old after the write removes the handled set.
    # The writer ADDS only `(new)-[:CORRECTS]->(old)` (reported separately), and
    # that edge does not exist yet, so it is correctly absent here.
    incident_at_old = proj.g.query(
        "MATCH (o:Point {id:$old})-[r]-() "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "RETURN count(r)",
        params={"old": old_id},
    ).result_set[0][0]
    return _preview_result(
        "tortoise_supersede", "supersede",
        found=True,
        transfer_edges=True,
        target={"old_id": old_id, "new_id": new_id},
        nodes_affected=n_old,
        nodes_removed=0,
        edges_transferred_from_old=removed_raw,
        edges_remaining_at_old=incident_at_old - len(handled_old_edge_ids),
        edges_created_at_new=len(created_edges) * succ_count,
        edges_already_present_at_new=len(already_present) * succ_count,
        successor_nodes=succ_count,
        edges_transferred=removed_raw,
        edges=created_edges + already_present,
        edges_dropped=dropped,
        edges_kept_attached=kept,
        corrects_edge={"type": "CORRECTS", "from": new_id, "to": old_id},
        status={"id": old_id, "to": "superseded", "outdated": True},
    )
