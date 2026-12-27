# Archived sdk-method `record_decision` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'record_decision'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def record_decision(self, approver_id: str | None = None,
                        artifact_id: str | None = None,
                        point_ids: list[str] | None = None,
                        decision_content: str | None = None,
                        *, decision_id: str | None = None,
                        selected_option_id: str | None = None,
                        goal_id: str | None = None,
                        promote_to_work: bool = False,
                        work_title: str | None = None) -> dict:
        """Record that a question was resolved — the human approval (#4282 row 21).

        ``beta-sdk-surface.md`` row 21: *"**Record that a question was resolved**, by
        this choice, at this time"*. The approved MCP row's absorber is this verb, so
        ``file_human_approval`` retires into it.

        The body is ``_file_human_approval``: an Event
        (``eventKind: humanApproval``) carrying full provenance, and unidirectional
        IMPL (``approvedBy``) edges to the approved claims, so dependent claims
        strengthen. Returns
        ``{event_id, decision_point_id, impl_operator_ids, confidence_delta}``,
        where ``decision_point_id`` is always ``None``.

        ⛔ #15147 S7 — THERE IS NO DECISION POINT ANY MORE. A decision is an
        ``:Event`` (``docs/plans/2026-12-03-decision-process-and-options.md`` §1),
        so the approval's own record is the Event and a second claim-shaped copy of
        it is the retired model. The key stays in the return as ``None`` rather than
        being removed: a removal is a breaking contract change for no benefit, and a
        ``None`` tells a caller the truth.

        Args:
            approver_id: Subject id (or name) of the human approving.
            artifact_id: Object id, or the url of the document Source, of the
                artifact approved (D10: a document is a ``:Source``, not a
                ``:Document`` node).
            point_ids: claim Point ids the approval covers (non-operator).
            decision_content: optional content override for the approval record
                (default ``"human approval of <artifact>"``).

        Decision-selection arm (additive, called with ``decision_id`` +
        ``selected_option_id`` instead of ``approver_id``/``artifact_id``/
        ``point_ids``): records ``selectedIn`` from the chosen option to the
        live decision Event, promotes a draft WorkItem option to ``live``, and
        when ``promote_to_work=True`` runs the shared Decision → Work handoff
        (create/promote the Initiative/WorkItem, ``addresses`` to ``goal_id``,
        and a durable semantic handoff edge — ``produces`` from the decision and
        ``realises`` from a newly-created WorkItem to the chosen option).

        ⛔ THE ``Args`` BLOCK IS PART OF THE CONTRACT, not decoration (#12915
        review F5). #5121/#5316 fixed the D10 wording *on the public verb* and
        ``tests/test_taxonomy.py::TestRetiredDocumentLabelClaims`` pins it there —
        the pin reads the phrase ``url of the document Source``. When this verb
        absorbed ``file_human_approval`` the corrected wording stayed on the now
        PRIVATE ``_file_human_approval`` and the public docstring was written
        without it, so the fix was invisible on the surface a caller reads. It is
        restored here rather than moving the pin onto a private name: the pin's
        subject is "the public approval verb must say what a document IS", and
        making the pin read a private helper would satisfy the letter of the test
        while deleting the guarantee.
        """
        selection_arm = (
            decision_id is not None or selected_option_id is not None
        )
        if selection_arm:
            if (approver_id is not None or artifact_id is not None
                    or point_ids is not None):
                raise ValueError(
                    "record_decision: the decision-selection arm (decision_id/"
                    "selected_option_id) and the humanApproval claims arm "
                    "(approver_id/artifact_id/point_ids) are separate calls — "
                    "pass one, not both")
            if not decision_id or not selected_option_id:
                raise ValueError(
                    "record_decision decision-selection arm requires both "
                    "decision_id and selected_option_id")
            return self._record_decision_selection(
                decision_id, selected_option_id, goal_id=goal_id,
                promote_to_work=promote_to_work, work_title=work_title)
        if approver_id is None or artifact_id is None or point_ids is None:
            raise ValueError(
                "record_decision requires approver_id, artifact_id and point_ids "
                "— or decision_id and selected_option_id for the "
                "decision-selection arm")
        return self._file_human_approval(approver_id, artifact_id, point_ids,
                                         decision_content)
