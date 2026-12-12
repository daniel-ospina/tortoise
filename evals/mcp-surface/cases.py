"""The MCP surface eval — one line per live tool, asserting the ANSWER, not a status.

The product surface is settled at 28 tools — 23 proposed at the owner's 2026-09-18
approval (`pr=4120`), a target of 26 at the 2026-09-22 amendment, and 27 since the
2026-10-17 `#3540` amendment (`docs/product/canonical-mcp-tools.md:22` states the
27/26 pair and owns the change; its `:32` records that "the **23** is this list's own
proposal count; the **MCP target was 26 at that ruling**", i.e. at the 09-22 amendment,
not at the 09-18 approval).
`tests/test_mcp_surface_eval.py` drives every line here over the authenticated
transport against the existing seeded fixture and asserts the `expect` fields;
a tool with no line fails that suite, so a 29th tool cannot arrive unmeasured.

`args` is a VALID request. `@name@` is a placeholder for a seeded value — the
fixture's own ids, so the expectation pins the thing the seed wrote rather than
"something came back". `expect` maps a dotted path into the answer (a list index,
or `#` for its length) to the value the contract states.

`why` says what the line proves. Where a tool's contract is genuinely narrower
than a happy path, the `why` says which arm this is and why the others are not
reachable on a fresh graph (see `ARM_GAPS` in `tests/test_13036_capstone_v2.py`).
"""

CASES = [
    {
        "tool": "tortoise_choices",
        "args": {"operation": "add", "word": "competesWith", "members": ["@claim@"]},
        "expect": {
            "ok": False,
            "receipt": "journal unavailable: this build cannot record the set's "
                       "membership \u2014 no event log is armed, so nothing could "
                       "survive a rebuild \u2014 arm the event log "
                       "(`TORTOISE_EVENT_LOG_BASE_DIR`) or use a hosted graph, "
                       "then retry",
        },
        "why": "§6.4/§9 `journal-less build`: this fixture's org SDK has NO event log armed, so the door REFUSES instead of writing a set that could not survive a rebuild — the third part names both remedies (arm `TORTOISE_EVENT_LOG_BASE_DIR`, or use a hosted graph). The success arm (`set created`) is not reachable on this seed for that reason, and is covered by `tests/test_15195_choice_sets.py` against a private lane whose SDK carries an event log (ARM_GAPS shape).",
    },
    {
        "tool": "tortoise_approve_merge",
        "args": {"candidate_id": "@claim@", "action": "reject"},
        "expect": {"error": "Point '@claim@' is not a dedup/temporal candidate"},
        "why": "a non-candidate must be REFUSED by name — the success arm needs an ambiguity pair the seed cannot mint (ARM_GAPS).",
    },
    {
        "tool": "tortoise_poll_events",
        "args": {"limit": 3},
        "expect": {"events.0.seq": 1, "events.0.type": "PointAdded", "events.#": 3},
        "why": "the stream starts at the seed's first write AND honours `limit=3` — a log that ignored the bound would answer more.",
    },
    {
        "tool": "tortoise_graph_set_recording",
        "args": {"recording": True},
        "expect": {"recording": True},
        "why": "the override is accepted and ROUND-TRIPPED through the graph handler: a real `graph_id` is resolved before the write (an unknown one 404s), and the value answered is the one sent. ⛔ LIMIT: the answer RESTATES the request (`hosted_api._apply_graph_recording_override` returns `{graph_id, recording: body.recording}`), so it does not prove the override was PERSISTED — re-reading it is a second call this one-line table does not chain, and the persisted value is not read back here.",
    },
    {
        "tool": "tortoise_get_entity",
        "args": {"id": "@claim@"},
        "expect": {"id": "@claim@", "content": "The capstone V2 lane proves payloads, not statuses."},
        "why": "the seeded claim comes back BY IDENTITY with the CONTENT it was written with — not the id we asked for restated.",
    },
    {
        "tool": "tortoise_create_entity",
        "args": {
            "type": "point",
            "name": "A surface-eval point",
            "props": {"statement": "The surface eval wrote this statement."},
        },
        "expect": {
            "node.statement": "The surface eval wrote this statement.",
            "identity.outcome": "minted",
        },
        "why": "the write path applies the props it was handed, not a default or an empty node. ⛔ LIMIT — BOTH halves are derivable from the request (`node.statement` is `props.statement`, `identity.outcome` is the constant `minted`), so a handler that minted nothing and echoed passes this line (MEASURED with a request-shaped stub); the created node is not read back here, and V2 owns the write.",
    },
    {
        "tool": "tortoise_delete_knowledge",
        "args": {"id": "@claim2@"},
        "expect": {"found": True, "deleted": False, "edges_removed": 2},
        "why": "the first call is a PREVIEW that FINDS the node and reports the 2 edges it would take with it. LIMIT: non-destruction is not re-read here — one line cannot chain a read-back, and `deleted` is the tool's own claim (V2 reads the node back instead).",
    },
    {
        "tool": "tortoise_get_historical_knowledge",
        "args": {"point_id": "@calibrated@", "at_date": "2030-01-01"},
        "expect": {"status": "found", "valid_point.content": "A calibrated seeded claim for the confidence arm."},
        "why": "a live point resolves to ITSELF as the valid point at a future date, through the chain walk.",
    },
    {
        "tool": "tortoise_link_entities",
        "args": {"relation": "IMPL", "from_id": "@claim@", "to_id": "@object@"},
        "expect": {"created": True, "direct_edge": "IMPL", "from": "@claim@", "to": "@object@"},
        "why": "`created` is this writer's real creation flag (a re-link answers false), so the edge was made between the endpoints asked for. ⛔ LIMIT — `direct_edge`/`from`/`to` are the request restated and `created: True` is a constant a stub can answer, so this line grades the door's reply shape and NOT the write (MEASURED with a request-shaped stub); the reply's endpoint fields have no get lane to be read back from, and V2 owns the edge.",
    },
    {
        "tool": "tortoise_graph_overview",
        "args": {"section": "structure_check"},
        "expect": {"0.type": "orphan_use_case", "0.id": "@use_case@"},
        "why": "the chain validator reports the seeded orphan by RULE — an empty list would mean it never ran.",
    },
    {
        "tool": "tortoise_search_knowledge",
        "args": {"query": "A calibrated seeded claim for the confidence arm.", "mode": "hybrid"},
        "expect": {"0.id": "@calibrated@", "0.point_kind": "statement"},
        "why": (
            "the best hit is the seeded CLAIM the query restates — VERBATIM, so the lexical "
            "and vector legs agree and the top-1 cannot flip per box (`#13886` r8). ⛔ The "
            "echo objection is answered by the SECOND assertion, not by the wording: an echo "
            "of the query has no `point_kind`, so it cannot satisfy `0.point_kind='statement'`. "
            "⛔ THIS CASE USED TO QUERY THE SEEDED DECISION, because a decision was a "
            "`pointKind: 'decision'` Point; #15147 S7 made it an Event, and this read walks "
            "`:Point` only — so the row is gone from the index and a query that still named it "
            "would be asserting a hit the product cannot serve — decision Events are not "
            "reachable from this read at all, which is filed as #15525. Any unique, "
            "verbatim-matching Point serves the property this line owns."
        ),
    },
    {
        "tool": "tortoise_list_knowledge",
        "args": {"kind": "source"},
        "expect": {"?url=@source@.sourceKind": "web"},
        "why": (
            "the source collection returns the seeded source with its kind — the query kept "
            "its WHERE. ⛔ SELECTED BY IDENTITY, NEVER BY ORDINAL: #15147 S10 writes one "
            "`decision:` :Source of provenance per stored reading (`SOURCE_URL_PREFIX`), so "
            "this collection legitimately carries reading sources alongside the seeded one, "
            "and `_list_sources` orders by `points DESC` — two rows tied at 0 points come "
            "back in whatever order the engine chooses. This line used to pin `0.url`, which "
            "graded that order and reded the moment a reading source existed (#15717). The "
            "selector is keyed on the row's IDENTITY (`url`), and `_lookup` refuses BOTH an "
            "absent match and an ambiguous one — so this line can never fall back to a "
            "position, and `sourceKind == 'web'` is still asserted."
        ),
    },
    {
        "tool": "tortoise_check_confidence",
        "args": {"topic": "@topic@"},
        "expect": {
            "0.content": "The capstone retrieval window ships in Q3.",
            "0.eventKind": "decision",
            "0.selected.#": 1,
        },
        "why": (
            "a topic resolves as an ENTITY and walks `aboutObject` to the seeded decision — "
            "which is a concluded decision EVENT (#15147 S7): `eventKind` names it as a "
            "decision and `selected` carries the selection §1 requires — a LIST of the chosen "
            "options (#15195 replaced the single-valued `outcome` with `selectedIn` edges) — "
            "while the retired `pointKind` key is gone. The seeded id is minted, so the line "
            "asserts the selection's LENGTH; `test_15147_surface.py` asserts its identity."
        ),
    },
    {
        "tool": "tortoise_explore_connections",
        "args": {"node_id": "@claim@", "hops": 1},
        "expect": {"entity.id": "@claim@", "connected.operators.0.op_type": "IMPL"},
        "why": "the BFS starts at the requested node and walks the seeded IMPL operator off it.",
    },
    {
        "tool": "tortoise_review_link_candidates",
        "args": {"kind": "connections"},
        # ⛔ NO `add.#` HERE (#15482). A COUNT over the whole queue is not this
        # tool's contract and not a property of this seed: the queue also holds
        # whatever ELSE clears the 0.72 band, and the seed's `calibrated` Point
        # (`tests/test_13036_capstone_v2.py` `s["calibrated"]`) sits at 0.747
        # under the dense bge-small cosine while the
        # TF-IDF fallback puts it below the band — so the same tree answered
        # `add.# = 3` on a CI runner that loads the model and `1` on a
        # keyword-only box. The number graded WHICH SIMILARITY ARM LOADED, not
        # the tool. What the arm must answer is arm-independent and is asserted
        # below: the engineered pair is verbatim-identical, so it scores 1.000
        # under either scorer, which `add.0.similarity` pins. (`add.0` is the
        # MOST-SIMILAR row — `_review_add` sorts most-similar-first — so on a
        # keyword-only box, where the queue holds one row, it is first vacuously;
        # the ORDER itself is a dense-arm observation, not something this line
        # exercises on both.) The depth row for this behaviour — the pair is
        # proposed, its payload, the ordering, and that the CONNECTED pair is
        # skipped — is `tests/test_13036_capstone_v2.py`'s
        # `test_review_link_candidates_answers_both_directions`, where it is
        # asserted over the pair itself rather than over a corpus total.
        "expect": {"add.0.similarity": 1.0, "prune": []},
        "why": "the engineered unconnected pair is proposed at full similarity (verbatim ⇒ 1.000 under the embedding cosine AND the TF-IDF fallback) — arm-independent — and `prune` is the empty list a crash would break. ⛔ LIMIT — the queue's LENGTH is not asserted: it is a function of the seeded corpus and of which similarity scorer loaded (#15482), not of this tool's contract; and `add.0` heading the queue is only meaningful on an arm whose queue holds more than one row (dense measured 3, keyword-only 1). The per-arm depth row in `tests/test_13036_capstone_v2.py` asserts the connected pair is skipped.",
    },
    {
        "tool": "tortoise_update_knowledge",
        "args": {"id": "@claim@", "props": {"statement": "The surface eval rewrote this statement."}},
        "expect": {"statement": "The surface eval rewrote this statement.",
                   "content": "The capstone V2 lane proves payloads, not statuses."},
        "why": "the revise verb applies the new field and answers with the node it changed, whose OTHER field (the seeded `content`) is what it was before the call. ⛔ LIMIT — a handler that read the node and merged the props without writing passes this (MEASURED with a read-only stub), so the line grades the answer's composition, not the persistence; V2's `test_update_knowledge_lands_and_is_read_back` grades the write.",
    },
    {
        "tool": "tortoise_supersede_knowledge",
        "args": {"old_id": "@claim2@", "new_id": "@review_pair.0@"},
        "expect": {"invalidated": True, "corrected_by": "@review_pair.0@", "edges_transferred": 1},
        "why": "the reply names the successor it corrected to, and `edges_transferred: 1` is the PRIMARY edge count, not the node's edge count: both of this seeded node's edges move (`delete_knowledge`'s preview on the same id reports `edges_removed: 2`) but the `IMPL` is counted and the `INPUT` mirror rides along uncounted — `sdk.py`'s own docstring says so (`edges_transferred` counts the PRIMARY edges (operator/direct/structural); the INPUT mirrors ride along uncounted). LIMIT: the `superseded` status is the tool's own claim — not re-read here (V2's family arm reads it back).",
    },
    {
        "tool": "tortoise_adjust_relationship",
        "args": {"id": "@operator@", "reason": "surface eval",
                 "magnitude": "strong", "charge": "decrease"},
        # #14936: the closed pair replaces the free numeric magnitude on this
        # (the LIVE) door. `strong` projects exactly onto the old 0.50, so the
        # derived `mitigation_strength` this case reads back is unchanged.
        "expect": {"content": "[MITIGATION] surface eval", "mitigation_strength": 0.50,
                   "pointKind": "statement", "baseline_set": True,
                   "baseline_source": "system-default"},
        "why": "the mitigation arm files a MITIGATION node carrying the stated reason and strength — and the answer carries the EP BASELINE the write froze (`baseline_set: True`, `baseline_source: 'system-default'`), which are the graph's own values, not the request's; `content`/`mitigation_strength`/`pointKind` alone are request-shaped and a stub can answer them. LIMIT: the mitigation node is not read back here; V2's `test_adjust_relationship_requires_reason_then_writes_a_mitigation` grades the write.",
    },
    {
        "tool": "tortoise_refresh_confidence",
        "args": {"scope": "dirty"},
        "expect": {"error.code": -32004},
        "why": "the refresh family is served by the hosted REST / stdio lane — the tenant door must REFUSE it, not answer.",
    },
    {
        "tool": "tortoise_write_question",
        "args": {"options": ["JSON", "YAML"], "evidence": ["JSON is already parsed here"], "choice": 0},
        "expect": {"option_ids.#": 2, "evidence_ids.#": 1},
        "why": "one ENTITY per option and one `statement` Point per evidence statement (#15147 S6). ⛔ LIMIT — `outcome` is new in this reply and it is the id of the option the caller CHOSE, but a minted id cannot be stated ahead of the call, so the `selected, not merely first` half is asserted in `tests/test_15147_surface.py` (choice=1 there) rather than here. LIMIT — these are the REQUEST's own counts (`len(options)`, `len(evidence)`), so a handler that minted nothing and counted the arguments satisfies them (MEASURED with a request-shaped stub). The answer also carries `decision_id` and minted `option_ids`, but a minted id is not a value that can be stated ahead of the call — the LIMIT is real, not a wording choice — and one line cannot chain the read-back that would resolve it, so V2 owns the write.",
    },
    {
        "tool": "tortoise_rank_options",
        "args": {"decision": "@rank_decision@"},
        "expect": {
            "decision_id": "@rank_decision@",
            "options.#": 2,
            "basis.kind": "scenario",
        },
        "why": (
            "the ranking is scoped to THAT decision's menu (two seeded options, no others), "
            "and every answer carries the `basis` marker that says the numbers came from a "
            "scenario rather than from stored belief — the one misreading the tool exists to "
            "prevent. ⛔ LIMIT — `options.#` is the seed's own count and `basis.kind` is a "
            "constant; the per-option `confidence` is a what-if this table cannot state ahead "
            "of the call, and the write-nothing property is a DIFFERENTIAL (a snapshot before "
            "and after), which one line cannot express. `tests/test_15147_surface.py` owns both."
        ),
    },
    {
        "tool": "tortoise_record_decision",
        "args": {
            "approver_id": "@subject@",
            "artifact_id": "@object@",
            "point_ids": ["@claim@", "@claim2@"],
            "decision_content": "The surface eval approved this.",
        },
        "expect": {"confidence_delta.@claim@": None, "confidence_delta.@claim2@": None},
        "why": "every covered claim is keyed in the answer BY ITS OWN ID — the two keys are the ids the request named, so a reply that keyed by position, by count, or by one shared key reds here. (The values are `None` because neither seeded point is calibrated, which is why the KEYS are what this line asserts, not the values.) ⛔ LIMIT — a stub that answers `{id: None}` for each requested id also passes, so the fan-out is graded but the WRITE is not; V2's family arm is where the decision is read back.",
    },
    {
        "tool": "tortoise_manage_sources",
        "args": {"action": "list"},
        "expect": {"sources.github_issues.enabled": True, "sources.agent_sessions.scope": "source"},
        "why": "the configured source set comes back as a non-empty three-row envelope, not an empty one. ⛔ LIMIT — stated because this is the one line in the table whose assertions are both weak: `scope` is a literal the handler emits unconditionally (`_sources_view`, `tortoise/mcp_server.py` — cited by symbol, not by line: three rows each emitting the `scope` literal, and a line number here rotted within a release) and `enabled` falls back to `default=True` when the projection carries no intent flag (`_flag_on`), so neither can distinguish \"read on\" from \"defaulted\". What this line proves is that `_sources_view` ran and the projection was not `_UNAVAILABLE`; the enable/disable WRITE and its read-back are V2's arm (`test_manage_sources_disable_arm_lands_and_is_read_back`).",
    },
    {
        "tool": "tortoise_register_source",
        "args": {"url": "https://surface-eval.test/a", "sourceKind": "web"},
        "expect": {"url": "https://surface-eval.test/a", "version": 1, "urlAliases.#": 1},
        "why": "the answer is a SERVER-SHAPED source record: `version` and `urlAliases` are fields the write produces, so the bare echo this line used to accept (the request's own `id`/`url`/`sourceKind`, MEASURED green) reds. ⛔ `#15735` (`#15702` slice 2) — `id` is the node's IMMUTABLE canonical key (`src_…`, minted at the door) and `url` is the mutable LOOKUP property, so the url is no longer its own identity and this line asserts the url the caller supplied, not `id == url`. The canonical id's own stability is a graph property (`tests/test_15735_source_canonical_id.py`), not a value this table can state. ⛔ what this does NOT prove either: `version` is `coalesce(s.version, 1)` on a first write and `urlAliases` is `[url]`, so a stub that also fabricates those two passes; the registration itself is not read back here — V2 owns the write.",
    },
    {
        "tool": "tortoise_manage_source_trust",
        "args": {"url": "@source@", "tier": "T1"},
        "expect": {"url": "@source@", "credibilityTier": "T1", "sourceKind": "web"},
        "why": "the tier is set on the source named by url AND the answer carries the node's OWN `sourceKind`, read from the graph (`sdk._set_source_tier` queries `MATCH (s:Source {url}) RETURN s.sourceKind` before writing), so `web` is a value the REQUEST cannot supply — an echo of the argument would have to omit it. LIMIT: the stored tier is not re-read by a second call here; V2 drives the round trip where it exists.",
    },
    {
        "tool": "tortoise_index_sources_from_directory",
        "args": {"directory": "/tmp"},
        "expect": {"error.code": -32004},
        "why": "a HOST filesystem walk is excluded from the tenant door by design — the refusal IS the contract.",
    },
    {
        # ⛔ THE LIVE DOOR, NOT THE SHIM (#15842 renamed row 16).
        # `tortoise_mine_knowledge_from_session` moved into `RETIRED_USE_INSTEAD`, so
        # `TOOL_REGISTRY` excludes it and `test_every_live_tool_has_a_line` reports this line
        # as `stale` while reporting the live `tortoise_ingest_knowledge` as `missing`. Both
        # are the same one-line defect: the table was not retargeted when the name moved.
        # `items=` is the arm that moved with it, so nothing the line measures changes.
        "tool": "tortoise_ingest_knowledge",
        "args": {"items": [{"wing": "surface", "room": "eval", "content": "A mined surface-eval fact."}]},
        "expect": {"filed": 1, "duplicates": 0},
        "why": "the item is filed ONCE — a re-send reporting a duplicate is the only other correct answer. ⛔ LIMIT — `filed` is the request's own item count and `duplicates: 0` is the constant an echo answers, so this line proves the door dispatched and nothing about the write (MEASURED with a request-shaped stub). The discriminating arm is the SECOND call to the same item (`filed: 0, duplicates: 1`), which a one-line-per-tool table cannot chain; V2 owns the write.",
    },
    {
        "tool": "tortoise_mine_knowledge_from_directory",
        "args": {"directory": "/tmp"},
        "expect": {"error.code": -32004},
        "why": "same HOST filesystem walk as indexing — the tenant door refuses it, and the refusal is asserted by code.",
    },
    {
        "tool": "tortoise_check_connection",
        "args": {},
        "expect": {"connected": True, "graph.namespace": "@org@"},
        "why": "the credential resolves to the tenant graph the fixture provisioned — the namespace, not just `connected`.",
    },
]
