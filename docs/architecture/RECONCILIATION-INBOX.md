---
title: "Reviewing cross-source changes in the Data Model"
type: engineering
domain: platform
doc_status: live
created: 2026-12-29
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: reconciliation inbox, verdicts, canonical drift
---

# Reviewing cross-source changes in the Data Model

Open **Map → Data Model → Entity Reconciliation** to compare sources and act on one
proposal. **Ontology & Packs** retains the type map and pack controls. The daily
Attention Stream stays separate. A connected-record count is a local preview of
visible neighbors. Changes in support for a commitment have their own
[definition and baseline](SUPPORT-DRIFT.md).

## Reading the inbox

`GET /v1/reconciliation/inbox` takes the workspace `graph_id`, an optional
`kind` (`held`, `unmerge`, `contradiction`, `drift`, `contested`, `link` or
`clarify`), and `limit` (default 5). `show_all=true` expands the selected
queue. The server applies visibility and suppression before counting or
ranking. The SDK suggestion pool evaluates up to 1,000 points using available
stored embeddings and returns up to 200 suggestions. Reviewing does not assert a link.

## Recording a decision

`POST /v1/reconciliation/feedback` takes `id`, `kind`, `verdict`, and the
selected `target_id` for a held mention with multiple candidates. For a duplicate
merge, send the displayed survivor (`pair_ids[1]`) as `target_id`. The server
looks up the proposal again. It derives the pair and features from graph data.
When a response includes `undo_id`, send it with the same item ID and kind
and `verdict="undo"`. The receipt is scoped to the graph and actor. Changed
records can invalidate a receipt. Refresh the queue to check the latest state.
Queue-only decisions hide a suggestion for the acting reviewer. The inbox
returns that reviewer's deferred receipts while the same proposal remains
visible to them, so reloading the dashboard preserves the restore action.

Sync continues to use the existing authorized drift writeback route. A dry run
does not confirm an external change. The official value changes only on
confirmation. Snooze lasts until the next sync for drift, and 14 days for
ordinary review items.

## Offline calibration

Each successful verdict appends a label to the graph's `ReconciliationFeedback`
collection and to `audit_events.detail.reconciliation` for the workspace.
The audit array contains a label per successful item, including partial batches.
Use `feedback_id` to deduplicate and `undo_of` to exclude reversed labels.
History and drift restores link to the decision for the matching pair or
entity and action timestamp. A restore with no matching human action remains
a restore and carries no positive or negative training judgment.
Separate deferred judgments and sync requests from positive and negative
matching examples. The audit labels contain identifiers and numeric features.
Verbatim text and private inverse state stay out of the training payload.
No thresholds change during a review. Undo receipts are graph-local and
should not be assumed to survive a projection rebuild.
