"""Private, graph-scoped receipts for reversing local reconciliation verdicts.

Only pass receipts read from the server's own store. No client-supplied state
is used to decide which nodes to mutate or which properties to restore.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from . import probabilistic_supersession as supersession
from .entity_hold import _candidates_of, _entity_row, _live_entity_target, _load_hold_item
from .memory_consolidation import _is_id_admitted, _load_visible_clarify_item
from .projection_eviction import _graph_query
from .sense_making import SenseMakingNotFoundError

_GUARD_FIELDS = (
    "never_merge_with",
    "dedup_rejected_targets",
    "dedup_target_id",
    "dedup_reviewed",
    "reviewed",
)
_STALE = "This item has changed since the decision. Refresh to review the latest evidence."


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _guards(row):
    return {key: row.get(key) for key in _GUARD_FIELDS}


def capture_separation(sdk, item_id, *, visibility):
    """Save only the fields that the symmetric never-merge writer owns."""
    item = _load_hold_item(sdk, item_id, visibility=visibility)
    before = {}
    for candidate in _candidates_of(item["payload"]):
        eid, row = _live_entity_target(sdk, candidate["id"], visibility=visibility)
        before[eid] = _guards(row)
    return before


def _created_digest(sdk, created):
    # Registration itself creates HAS_KIND. Any other relationship, a
    # changed kind assignment, or an ambiguous SDK delete key blocks undo.
    rows = (
        sdk._get_proj()
        .g.ro_query(
            "MATCH (n) WHERE n.id = $eid OR n.eventId = $eid OR n.url = $eid "
            "WITH n LIMIT 2 WITH collect(n) AS matches WHERE size(matches)=1 "
            "WITH matches[0] AS n "
            "RETURN properties(n), size([(n)-[r]-() | 1]), [(n)-[:HAS_KIND]->(c:Concept) | c.id]",
            params={"eid": created},
        )
        .result_set
    )
    if len(rows) != 1 or rows[0][1] != len(rows[0][2]):
        return None
    return _digest([rows[0][0], sorted(rows[0][2])])


def separation_receipt(sdk, before, res):
    if set(before) != set(res["never_merge_with"]):
        raise ValueError(_STALE)
    created = res["entity_id"]
    return {
        "entity_id": created,
        "resolved_at": res["resolved_at"],
        "before": before,
        "after": {eid: _guards(_entity_row(sdk, eid)) for eid in before},
        "created_digest": _created_digest(sdk, created),
    }


def _undo_separation(sdk, item_id, receipt, visibility, authorize):
    """Remove only an untouched identity minted by this exact hold resolution."""
    created = receipt["entity_id"]
    g = sdk._get_proj().g
    labels = {}
    for eid in (created, *receipt["before"]):
        live, row = _live_entity_target(sdk, eid, visibility=visibility)
        if live != eid:
            raise ValueError(_STALE)
        authorize(eid)
        labels[eid] = row["_label"]
        if eid == created:
            if (
                not receipt["created_digest"]
                or _created_digest(sdk, created) != receipt["created_digest"]
            ):
                raise ValueError(_STALE)
        elif _guards(row) != receipt["after"][eid] or created not in row.get(
            "never_merge_with", []
        ):
            raise ValueError(_STALE)

    params = {"cid": item_id, "eid": created, "at": receipt["resolved_at"]}
    claimed = _graph_query(
        g,
        "MATCH (c:ConsolidationClarify {id:$cid}) "
        "WHERE c.status='accepted' AND c.resolvedAction='keep_separate' "
        "AND c.resolvedEntityId=$eid AND c.resolvedAt=$at AND c.updatedAt=$at "
        "SET c.status='undoing' RETURN count(c)",
        params=params,
    ).result_set
    if not claimed or claimed[0][0] != 1:
        raise ValueError(_STALE)

    # Use the same journaled SDK writers as the forward operation. Do the
    # destructive step last so a denied update leaves the new identity intact.
    changed = []
    try:
        for eid, prior in receipt["before"].items():
            sdk._update_merge_entity(eid, labels[eid], **prior)
            changed.append(eid)
        if _created_digest(sdk, created) != receipt["created_digest"]:
            raise ValueError(_STALE)
        if not sdk.delete_knowledge(created):
            raise ValueError(_STALE)
    except Exception:
        for eid in changed:
            sdk._update_merge_entity(eid, labels[eid], **receipt["after"][eid])
        _graph_query(
            g,
            "MATCH (c:ConsolidationClarify {id:$cid}) WHERE c.status='undoing' "
            "SET c.status='accepted'",
            params={"cid": item_id},
        )
        raise
    _reopen_proposal(g, item_id)


def _reopen_proposal(g, item_id):
    reopened = _graph_query(
        g,
        "MATCH (c:ConsolidationClarify {id:$cid}) WHERE c.status='undoing' "
        "SET c.status='open', c.updatedAt=$now "
        "REMOVE c.resolvedAction, c.resolvedEntityId, c.resolvedAt, c.resolutionGuardJson, "
        "c.acceptedBy, c.snoozedUntil, c.undoFeedbackId, c.undoCleanup RETURN count(c)",
        params={"cid": item_id, "now": datetime.now(UTC).isoformat()},
    ).result_set
    if not reopened or reopened[0][0] != 1:
        raise ValueError(_STALE)


def _proposal_rows(sdk, pair):
    rows = {}
    for eid in pair:
        row = _entity_row(sdk, eid)
        if not row:
            raise ValueError(_STALE)
        rows[eid] = row
    return rows


def proposal_guards(sdk, pair):
    return {eid: _guards(row) for eid, row in _proposal_rows(sdk, pair).items()}


def reverse_proposal_merge(sdk, context, merge, visibility):
    """Undo acceptance without recording the rejection of explicit Unmerge."""
    proj = sdk._get_proj()
    receipt = context.inverse
    candidate = receipt["entity_id"]
    target = receipt["target_id"]
    item_id = context.item["id"]
    item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
    minted = "created_digest" in receipt
    if (
        not merge
        or merge.get("merged_id") != candidate
        or merge.get("survivor_id") != target
        or merge.get("merge_id") != receipt["merge_id"]
    ):
        raise ValueError(_STALE)
    proposal = "MATCH (c:ConsolidationClarify {id:$cid}) WHERE c.updatedAt=$at AND c.kind=$kind "
    if minted:
        if item["kind"] != "entity_hold" or merge.get("hold_item_id") != item_id:
            raise ValueError(_STALE)
        proposal += (
            "AND c.resolvedAction='merge' AND c.resolvedEntityId=$target AND c.resolvedAt=$at "
        )
    elif (
        item["kind"] != "merge_entities"
        or item["payload"].get("candidate_id") != candidate
        or item["payload"].get("survivor_id") != target
    ):
        raise ValueError(_STALE)
    params = {
        "cid": item_id,
        "kind": item["kind"],
        "target": target,
        "at": receipt["resolved_at"],
        "fid": context.undo_id,
    }
    pending = proj.g.ro_query(
        proposal + "AND c.status='undoing' AND c.undoFeedbackId=$fid RETURN c.undoCleanup",
        params=params,
    ).result_set
    if pending:
        cleanup = json.loads(pending[0][0])
    else:
        if minted:
            if (
                not receipt["created_digest"]
                or _created_digest(sdk, candidate) != receipt["created_digest"]
            ):
                raise ValueError(_STALE)
            prior = proposal_guards(sdk, [target])
        else:
            prior = receipt["before"]
            if (
                merge.get("reversed")
                or proposal_guards(sdk, [candidate, target]) != receipt["after"]
            ):
                raise ValueError(_STALE)
        claimed = _graph_query(
            proj.g,
            proposal + "AND c.status='accepted' SET c.status='undoing' RETURN count(c)",
            params=params,
        ).result_set
        if not claimed or claimed[0][0] != 1:
            raise ValueError(_STALE)
        try:
            sdk._reverse_entity_merge(merged_id=candidate, merge_id=receipt["merge_id"])
        except Exception:
            _graph_query(
                proj.g,
                proposal + "AND c.status='undoing' SET c.status='accepted'",
                params=params,
            )
            raise
        # Reversal normally installs a symmetric rejection. Undo restores the
        # previous verdicts instead. Pin retries to the same post-reversal state.
        cleanup = {
            "prior": prior,
            "guarded": proposal_guards(sdk, prior),
            "digest": _created_digest(sdk, candidate) if minted else None,
        }
        _graph_query(
            proj.g,
            proposal + "AND c.status='undoing' SET c.undoFeedbackId=$fid, c.undoCleanup=$cleanup",
            params={**params, "cleanup": json.dumps(cleanup)},
        )
    if minted and (not cleanup["digest"] or _created_digest(sdk, candidate) != cleanup["digest"]):
        raise ValueError(_STALE)
    rows = _proposal_rows(sdk, cleanup["prior"])
    current = {eid: _guards(row) for eid, row in rows.items()}
    for eid, state in current.items():
        if state not in (cleanup["guarded"][eid], cleanup["prior"][eid]):
            raise ValueError(_STALE)
    for eid, prior in cleanup["prior"].items():
        if current[eid] != prior:
            sdk._update_merge_entity(eid, rows[eid]["_label"], **prior)
    if minted and not sdk.delete_knowledge(candidate):
        raise ValueError(_STALE)
    _reopen_proposal(proj.g, item_id)


def undo_local(sdk, *, item_id, verdict, receipt, visibility, authorize):
    """Reverse one still-current verdict after rechecking the caller's visibility."""
    proj = sdk._get_proj()
    item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
    if verdict == "keep_separate":
        if item["kind"] != "entity_hold":
            raise ValueError(_STALE)
        _undo_separation(sdk, item_id, receipt, visibility, authorize)
    elif verdict in ("snooze", "dismiss"):
        status = "dismissed" if verdict == "dismiss" else "open"
        rows = _graph_query(
            proj.g,
            "MATCH (c:ConsolidationClarify {id:$cid}) "
            "WHERE coalesce(c.status,'open')=$status AND c.updatedAt=$at "
            "AND ($status='dismissed' OR c.snoozedUntil IS NOT NULL) "
            "SET c.status='open', c.updatedAt=$now REMOVE c.snoozedUntil RETURN count(c)",
            params={
                "cid": item_id,
                "at": receipt["updated_at"],
                "status": status,
                "now": datetime.now(UTC).isoformat(),
            },
        ).result_set
        if not rows or rows[0][0] != 1:
            raise ValueError(_STALE)
    else:
        raise ValueError("Unsupported local verdict")
    return {"item_id": item_id, "status": "open", "action": "restore"}


def _endpoint(sdk, eid, visibility):
    endpoint = supersession._resolve_node(sdk._get_proj(), eid)
    if not endpoint or endpoint[3] != eid or not _is_id_admitted(eid, visibility=visibility):
        raise SenseMakingNotFoundError("Supersession not found")
    return endpoint


def _contest_state(endpoint):
    _, labels, props, _ = endpoint
    keys = set(supersession.SUPERSESSION_STATE_PROPS)
    if "Point" in labels:
        keys |= set(supersession._SUPERSESSION_POINT_REVIEW_PROPS)
    return {key: props.get(key) for key in keys}


def capture_contest(sdk, old_id, new_id, *, visibility):
    """Remember the pending band and evidence metadata, excluding node content."""
    old = _endpoint(sdk, old_id, visibility)
    new = _endpoint(sdk, new_id, visibility)
    props = old[2]
    if (
        props.get("supersessionBand")
        not in (
            supersession.BAND_LIKELY_SUPERSEDED,
            supersession.BAND_UNVERIFIED_CHALLENGE,
        )
        or props.get("supersessionCandidateId") != new_id
    ):
        raise ValueError(_STALE)
    return {
        "old_id": old_id,
        "new_id": new_id,
        "old": _contest_state(old),
        "new": _contest_state(new),
    }


def _contest_digest(endpoint):
    props = endpoint[2]
    return _digest([_contest_state(endpoint), props.get("status"), props.get("supersededBy")])


def contest_receipt(sdk, before, res):
    if before["old_id"] != res["old_id"] or before["new_id"] != res["new_id"]:
        raise ValueError(_STALE)
    return {
        **before,
        "action": res["action"],
        "after": [
            _contest_digest(_endpoint(sdk, before[key], None)) for key in ("old_id", "new_id")
        ],
    }


def restore_contest(sdk, receipt, *, visibility, authorize, actor_id=None):
    """Reactivate via the lifecycle writer, then put the challenge back in review."""
    proj = sdk._get_proj()
    old_id, new_id = receipt["old_id"], receipt["new_id"]
    old, new = (_endpoint(sdk, eid, visibility) for eid in (old_id, new_id))
    if [_contest_digest(old), _contest_digest(new)] != receipt["after"]:
        raise ValueError(_STALE)
    authorize(old_id)
    authorize(new_id)
    if receipt["action"] == "approved_and_locked_in":
        target = supersession.resolve_transition_target(
            proj,
            old_id,
            explicit_old_id=old_id,
            explicit_new_id=new_id,
        )
        supersession.restore_superseded_node(sdk, old_id, actor_id=actor_id, resolved=target)
    elif receipt["action"] != "rejected_keep_previous":
        raise ValueError("Unsupported supersession action")

    # Only restore supersession/review fields. Keep the restoration audit stamp.
    now = datetime.now(UTC).isoformat()
    params = {"a": old[0], "b": new[0], "old_id": old_id, "new_id": new_id}
    assignments = []
    for alias, name, endpoint in (("a", "old", old), ("b", "new", new)):
        for key in sorted(_contest_state(endpoint)):
            if key in ("supersessionRestoredAt", "supersessionRestoredBy"):
                continue
            param = f"{alias}_{key}"
            params[param] = now if key == "supersessionUpdatedAt" else receipt[name][key]
            assignments.append(f"{alias}.{key} = ${param}")
    rows = _graph_query(
        proj.g,
        "MATCH (a), (b) WHERE ID(a)=$a AND ID(b)=$b "
        "AND coalesce(a.id, a.eventId, a.url)=$old_id "
        "AND coalesce(b.id, b.eventId, b.url)=$new_id "
        "AND a.supersessionCandidateId IS NULL SET " + ", ".join(assignments) + " RETURN count(a)",
        params=params,
    ).result_set
    if not rows or rows[0][0] != 1:
        raise ValueError(_STALE)
    for gid, labels, _, eid in (old, new):
        label = supersession._supersession_label(labels)
        supersession._journal_supersession_state(
            sdk,
            proj,
            label,
            eid,
            gid=gid,
            include_point_review=label == "Point",
        )
    return {"old_id": old_id, "new_id": new_id, "action": "restore_contest"}


def reopen_accepted(sdk, item_id, *, visibility):
    """Return the accepted link proposal to review after its link is undone."""
    proj = sdk._get_proj()
    item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
    if item["kind"] not in ("link_claim", "spine_bridge", "cross_source_conflict"):
        raise ValueError(_STALE)
    rows = _graph_query(
        proj.g,
        "MATCH (c:ConsolidationClarify {id:$cid}) "
        "WHERE c.status='accepted' AND c.updatedAt=$at "
        "SET c.status='open', c.updatedAt=$now REMOVE c.acceptedBy RETURN count(c)",
        params={"cid": item_id, "at": item["updated_at"], "now": datetime.now(UTC).isoformat()},
    ).result_set
    if not rows or rows[0][0] != 1:
        raise ValueError(_STALE)


def capture_unmerge(sdk, pre_receipt):
    """Remember only the fields the automatic unmerge rejection will overwrite."""
    from .entity_hold import _as_id_list

    if not pre_receipt:
        return None
    candidate, survivor = pre_receipt["merged_id"], pre_receipt["survivor_id"]
    before = {}
    for eid, peer in ((candidate, survivor), (survivor, candidate)):
        row = _entity_row(sdk, eid)
        if not row or peer in _as_id_list(row.get("never_merge_with")):
            # Unmerge remains possible, but a prior guard must never be lifted by redo.
            return None
        before[eid] = _guards(row)
    return before


def _merge_footprint(sdk, candidate, survivor):
    """Cover everything the existing merge writer may move, including new edges."""
    from .entity_hold import _as_id_list
    from .entity_resolver import _collect_candidate_incident_edges, _dependents_of

    g = sdk._get_proj().g
    source, target = _entity_row(sdk, candidate), _entity_row(sdk, survivor)
    if not source or not target or source.get("resolved_from") or target.get("resolved_from"):
        raise ValueError(_STALE)
    edges = _collect_candidate_incident_edges(g, source["_label"], candidate, survivor)
    dependents = sorted(_dependents_of(g, candidate))
    partners = {
        eid: (_entity_row(sdk, eid) or {}).get("never_merge_with")
        for eid in _as_id_list(source.get("never_merge_with"))
        if eid != survivor
    }
    return _digest([source, target, edges, dependents, partners]), edges, dependents, partners


def unmerge_receipt(sdk, before, rev):
    if before is None:
        return None
    candidate, survivor = rev["merged_id"], rev["survivor_id"]
    if set(before) != {candidate, survivor}:
        raise ValueError(_STALE)
    return {
        "merged_id": candidate,
        "survivor_id": survivor,
        "merge_id": rev["merge_id"],
        "before": before,
        "digest": _merge_footprint(sdk, candidate, survivor)[0],
    }


def redo_merge(sdk, receipt, *, visibility, authorize):
    """Undo explicit Unmerge only while the exact reversed pair is unchanged."""
    from .entity_hold import _as_id_list
    from .entity_resolver import apply_entity_merge, get_merge_receipt

    candidate, survivor = receipt["merged_id"], receipt["survivor_id"]
    graph = sdk._get_proj().g
    rows = {}
    for eid, peer in ((candidate, survivor), (survivor, candidate)):
        live, row = _live_entity_target(sdk, eid, visibility=visibility)
        if live != eid or peer not in _as_id_list(row.get("never_merge_with")):
            raise ValueError(_STALE)
        authorize(eid)
        rows[eid] = row
    prior = get_merge_receipt(graph, merged_id=candidate, _unfiltered=True)
    if (
        not prior
        or prior["merge_id"] != receipt["merge_id"]
        or prior["survivor_id"] != survivor
        or not prior.get("reversed")
    ):
        raise ValueError(_STALE)
    digest, edges, dependents, partners = _merge_footprint(sdk, candidate, survivor)
    if digest != receipt["digest"]:
        raise ValueError(_STALE)
    # Match the existing batch-accept authorization boundary. Re-evaluate on
    # undo because grants and the set of visible sources may have changed.
    affected = set(dependents) | set(partners)
    for edge in edges:
        peer = edge["peer_id"]
        if edge["peer_id_prop"] != "id":
            matches = graph.ro_query(
                "MATCH (n) WHERE (n.eventId=$peer OR n.url=$peer) AND $label IN labels(n) "
                "RETURN coalesce(n.id,n.eventId,n.url)",
                params={"peer": peer, "label": edge["peer_label"]},
            ).result_set
            if len(matches) != 1:
                raise ValueError(_STALE)
            peer = matches[0][0]
        affected.add(peer)
    refs = set(prior.get("sourceScope") or []) | set(
        _as_id_list(rows[survivor].get("never_merge_with"))
    )
    for other_guards in partners.values():
        refs |= set(_as_id_list(other_guards))
    for eid in affected | refs:
        if not _is_id_admitted(eid, visibility=visibility):
            raise SenseMakingNotFoundError("Entity not found")
    for eid in affected:
        authorize(eid)

    if _merge_footprint(sdk, candidate, survivor)[0] != digest:
        raise ValueError(_STALE)
    # Preserve all unrelated guards in their *post-unmerge* state. The normal
    # merge writer will re-propagate them and mint fresh reversible provenance.
    changed = []
    try:
        for eid, peer in ((candidate, survivor), (survivor, candidate)):
            previous = receipt["before"][eid]
            if peer in _as_id_list(previous.get("never_merge_with")):
                raise ValueError(_STALE)
            retained = [x for x in _as_id_list(rows[eid].get("never_merge_with")) if x != peer]
            sdk._update_merge_entity(
                eid, rows[eid]["_label"], **{**previous, "never_merge_with": retained or None}
            )
            changed.append(eid)
        accepted = prior.get("added_accepted_mentions") or []
        result = apply_entity_merge(
            sdk,
            candidate,
            survivor,
            method="clarify",
            similarity=prior.get("similarity", 1.0),
            hold_item_id=prior.get("hold_item_id"),
            accepted_kind=accepted[0] if prior.get("hold_item_id") and accepted else None,
        )
    except Exception:
        for eid in changed:
            sdk._update_merge_entity(eid, rows[eid]["_label"], **_guards(rows[eid]))
        raise
    return {
        "action": "merge",
        "merged_id": candidate,
        "survivor_id": survivor,
        "merge_id": result["merge_id"],
    }
