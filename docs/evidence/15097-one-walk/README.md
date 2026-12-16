---
title: "#15097 — `explore_connections`: one walk, two views"
type: evidence
domain: platform
doc_status: live
created: 2026-12-04
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, connection traversal, `explore_connections`
aboutObjects: "#15097, #15117, tortoise/sdk.py, tools/test_lane.py, docs/evidence/15097-one-walk/measure.py"
---

# #15097 — `explore_connections`: one walk, two views

The customer's evidence Points were wired to a `:Source` (`extractedFrom`), to
their `:Session` (inbound `CONTAINS`), to an `:Object` (`aboutObject`) and to a
NAND peer — and `tortoise_explore_connections(include_content=True)` answered
`{"result":[]}` for them. This bundle records the same graph measured on BOTH
arms, before and after the fix.

Reproduce with `measure.py` in this directory against any reachable graph:

```bash
uv run python tools/test_lane.py uri        # start a private lane container
eval "$(uv run python tools/test_lane.py uri)"   # …then run the script under it
uv run python docs/evidence/15097-one-walk/measure.py
```

## BEFORE — base `f46378b20d`

```text
── include_content=False (the profile arm) ──
  connected.points: ['1a23d3bec14-ad3c176fb2cc', 'doc://15097-customer-evidence.md',
                     'sess-15097-customer', '1a23d3beba0-be1dc11f01bf']
  connected.documents: []
  connected.events: []
  connected.subjects: []
  connected.objects: ['1a23d3bebde-003f42963ea2']

── include_content=True (the expand arm) ──
  1 entries
    {"related_id": "1a23d3beba0-be1dc11f01bf", "bucket": null, "mechanism": "NAND",
     "direction": "outgoing", "content": "the deploy was clean"}

  neighbours the expand arm MISSED: ['source', 'session', 'object']
```

Both symptoms, verbatim:

* the **expand** arm reported **1** of the Point's 4 neighbours — the epistemic
  accessor's NAND row, and nothing else. A caller reading that sees an almost
  isolated claim, and on a provenance-only Point (no epistemic edge at all) it
  sees `[]`;
* the **profile** arm filed the `:Source`, the `:Session` and the NAND **operator**
  under `points` (all four ids in that one bucket) while `connected.documents`
  stayed empty — the category error that made the typed buckets read as
  "no connections".

The pre-fix test run (`tests/test_15097_one_walk.py` on this base) is recorded in
the PR body: **7 of 8 arms red**, the eighth being the guard that the fix must not
start reporting operators as peers.

## AFTER — this branch

```text
── include_content=False (the profile arm) ──
  connected.points:    ['1a23d3bbfff-20681c426ab4']          # the peer CLAIM
  connected.operators: ['1a23d3bc01e-614da9cd5e6e']          # the NAND operator
  connected.documents: ['doc://15097-customer-evidence.md']  # the :Source
  connected.events:    []
  connected.subjects:  []
  connected.objects:   ['1a23d3bc00b-9d6dcb599ba1']
  connected.sessions:  ['sess-15097-customer']
  connected.other:     []

── include_content=True (the expand arm) ──
  4 entries
    {"related_id": "1a23d3bbfff-20681c426ab4", "bucket": "points", "mechanism": "NAND",
     "direction": "outgoing", "content": "the deploy was clean"}
    {"related_id": "doc://15097-customer-evidence.md", "bucket": "documents",
     "mechanism": "extractedFrom", "direction": "outgoing", "content": "doc://…"}
    {"related_id": "1a23d3bc00b-9d6dcb599ba1", "bucket": "objects",
     "mechanism": "aboutObject", "direction": "outgoing", "content": "checkout service"}
    {"related_id": "sess-15097-customer", "bucket": "sessions", "mechanism": "CONTAINS",
     "direction": "incoming", "content": ""}

  neighbours the expand arm MISSED: none
```

Notes on what the AFTER block does **not** show, on purpose:

* the operator is **not** an entry. It is the `operator_id` of the NAND entry —
  a relationship's mechanism is not a peer belief. The profile arm reports it
  under `connected.operators`;
* the `:Session` entry's `related_content` is `""`. That is the honest answer:
  a `:Session` carries no free text (raw turn text lives in the journal/Postgres,
  never on the node — STORAGE-ARCHITECTURE §9.1 D1), and its identity is already
  `related_id`;
* the `:Source` entry's text is its `url`. The stored payload a Source may carry
  is withheld by the same `#3998` filter the profile arm uses — the wider arm does
  not open a disclosure.
