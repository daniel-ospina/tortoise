"""The MCP SELECTION eval — given a real query and a realistic tool load, which tool?

`evals/mcp-surface/` proves each tool **answers** what its contract states. It calls one
tool at a time and never makes a choice, so it cannot answer the question a user's agent
faces: with our tools and other servers' tools already loaded, which door does it reach
for? This is that instrument. `run.py` scores it and self-checks it on every invocation —
see this directory's README for what each transport can and cannot conclude.

Two `evals/README.md` conventions apply. **Every item carries >=2 wordings** (`queries`):
one wording in the tool's own vocabulary measures string matching, so the rest are the
user's. **A label is not a claim about what an agent *should* want** — it is the tool whose
shipped description makes it the answer, and `why` names the sibling it is designed to
confuse with, so a mislabel is visible instead of authoritative. Where two answers are
defensible the item says `arguable: True` and is excluded from the counts.
"""

META = {
    "eval": "mcp-selection",
    "title": "Does an agent pick the right Tortoise tool when ~30 foreign tools are also loaded?",
    "description": (
        "Real queries a user would type, against the live TOOL_REGISTRY descriptions, in two "
        "conditions: our surface alone, and our surface plus a FIXED set of 30 tools from "
        "unrelated servers. Two bands: easy (one tool plainly owns the intent) and confusable "
        "(four clusters whose members compete for one wording)."
    ),
    "question": "Under a realistic aggregate tool load, does the shipped description select its own tool?",
    "failure_means": (
        "A miss on an EASY item is a description that does not say what the tool is — the agent "
        "reaches for a neighbour and the call is refused or wrong. A miss on a CONFUSABLE item is "
        "the measured defect this eval exists for: four semantically overlapping tools cost up to "
        "27 accuracy points while 22->110 distinct tools cost <1, so an overlap miss is the one "
        "that compounds. The two are never averaged: an easy miss means a door is invisible, a "
        "confusable miss means a cluster is undifferentiated, and the fixes differ."
    ),
    "label_schema": {
        "band": "easy | confusable — the two failure classes, reported apart",
        "queries": ">=2 wordings of ONE intent; the first is the plain form, the rest are the user's",
        "tool": "the tool name the shipped description makes correct",
        "args": "the ONE discriminating argument (the sibling would need a different one)",
        "why": "the sibling this item is designed to confuse with, and what separates them",
        "arguable": "present-and-True only where two answers are defensible; excluded from counts",
    },
    "source_of_truth": (
        "Each `why` names the sibling the item is designed to confuse with and the distinction "
        "the shipped descriptions draw between them — paraphrased, not quoted, so a label does "
        "NOT break on a copy edit. `check()` holds what a mechanical check can hold: the label's "
        "tool must be live, and the item must name a discriminating `args` key. ⛔ It does NOT "
        "resolve that key against the tool's handler signature — a label keyed to a renamed "
        "PARAMETER passes `--check` and then scores an argument miss on every answer, so an "
        "argument rename must be swept through here by hand (round 5 measured exactly that)."
    ),
    "bands": {
        "easy": "one tool plainly owns the intent; a miss means the description is not legible for its own job",
        "confusable": "a cluster member is a plausible answer from the wording alone; the measured hazard",
    },
}

# One item per line group: `queries` (>=2), `tool`, the discriminating `args`, `why`.
EASY = [
    {"queries": ["get me the thing with id 6f1c2a90-3b44-4a11-9d0e-2c7b5f8a1d33", "pull up 6f1c2a90-3b44-4a11-9d0e-2c7b5f8a1d33"], "tool": "tortoise_get_entity", "args": {"id": "@"},
     "why": "an identity read by id; `tortoise_search_knowledge` takes text, not an id."},
    {"queries": ["that note is wrong, delete it for good", "scrap that note entirely"], "tool": "tortoise_delete_knowledge", "args": {"id": "@"},
     "why": "a destructive removal; `supersede_knowledge` is the sibling and it KEEPS the node."},
    {"queries": ["what events have happened since cursor 7", "anything new after offset 7"], "tool": "tortoise_poll_events", "args": {"limit": 10},
     "why": "the event stream — nothing else takes a cursor."},
    {"queries": ["how confident are we in the claim about seat-based pricing", "what is our belief level on the seat-pricing claim"], "tool": "tortoise_check_confidence", "args": {"claim_id": "@"},
     "why": "`claim_id` is the EP posterior read; a topic read uses `topic=`."},
    {"queries": ["rank the deployment options we are weighing for the new region", "of the candidates on the table for the region decision, which one looks strongest"], "tool": "tortoise_rank_options", "args": {"decision": "@"},
     "why": "a NUMBER per option, comparing candidates AGAINST EACH OTHER; `check_confidence` reads one "
            "claim's posterior instead, and `write_question` only records the menu without scoring it."},
    {"queries": ["this claim was replaced by the newer one, keep the history", "move the old belief to the new one but do not lose the old"], "tool": "tortoise_supersede_knowledge", "args": {"old_id": "@", "new_id": "@"},
     "why": "supersede keeps the old node and moves the edges; retract is `update_knowledge`."},
    {"queries": ["recompute confidence for everything that has gone stale", "refresh beliefs on whatever has drifted"], "tool": "tortoise_refresh_confidence", "args": {"scope": "dirty"},
     "why": "the WRITE that recomputes; `check_confidence` only reads a posterior."},
    {"queries": ["ingest this conversation we just had into memory", "save what we just discussed from this session"], "tool": "tortoise_ingest_knowledge", "args": {"conversation": "@"},
     "why": "one session, extracted; the directory twin is the batch form. The label must be the "
            "CANONICAL door: `#15842` retired `tortoise_mine_knowledge_from_session` forward into it, and "
            "that shim now lives in `RETIRED_TOOL_REGISTRY` — served only through the warning shim, never "
            "advertised (`TOOL_REGISTRY = [t for t in _ENTRY_DECLARATIONS if t.name not in "
            "RETIRED_USE_INSTEAD]`), which is why `run.py`'s label check refuses it and why this label was "
            "retargeted here. `check()` refuses BOTH directions: the stale label, and the live door it "
            "would leave uncovered. So a miss that names the shim is an OFF-CATALOGUE reach for a name "
            "the model was never shown (the `off_catalogue` counter), not a deprecated-door choice — read "
            "it as 'reached outside the surface', never as 'cannot do the task' (#15842 fallout, #15876 "
            "family)."},
    {"queries": ["register every file in /srv/handbook as a source", "add the files under /srv/handbook as things we read"], "tool": "tortoise_index_sources_from_directory", "args": {"directory": "/srv/handbook"},
     "why": "indexing DECLARES sources and extracts nothing; mining is the extracting twin."},
    {"queries": ["extract the knowledge out of every file in /srv/handbook", "pull the claims out of all the files in /srv/handbook"], "tool": "tortoise_mine_knowledge_from_directory", "args": {"directory": "/srv/handbook"},
     "why": "the batch EXTRACTOR; `index_sources_from_directory` registers without extracting."},
    {"queries": ["start recording everything that happens in this graph", "turn on session recording for this graph"], "tool": "tortoise_graph_set_recording", "args": {"recording": True},
     "why": "the recording override; `poll_events` reads a stream that already exists."},
    {"queries": ["record that Mem0, Zep and Letta are the alternatives we are weighing for memory", "keep track that those three vendors compete with each other in the memory arena"], "tool": "tortoise_choices", "args": {"operation": "add", "members": ["@", "@", "@"]},
     "why": "a SET of alternatives needs the set door; three Points do not express membership."},
    {"queries": ["approve merging that duplicate candidate into the original", "yes, merge the duplicate they flagged"], "tool": "tortoise_approve_merge", "args": {"candidate_id": "@", "action": "merge"},
     "why": "the dedup queue's own decision door; suggestions are `review_link_candidates`."},
]

# cluster 1 — WRITE: create / update / ask / decide (+ the newest neighbour)
CLUSTER_WRITE = [
    {"queries": ["add Maya from finance as a person we work with", "Maya in finance is someone we deal with, put her in"], "tool": "tortoise_create_entity", "args": {"type": "subject"},
     "why": "a NEW actor is a Subject entity; `write_question`/`record_decision` are epistemic moves."},
    {"queries": ["the pricing page says we charge per seat, save that as something we believe", "note down that our rate is per seat, as a belief"], "tool": "tortoise_create_entity", "args": {"type": "point"},
     "why": "a belief is a Point; the actor above is a Subject. Both are `type=` on one door."},
    {"queries": ["Maya's title changed, she is VP of Finance now", "update Maya, she got promoted to VP Finance"], "tool": "tortoise_update_knowledge", "args": {"id": "@", "props": {}},
     "why": "a field on an EXISTING node is a revise; `create_entity` would mint a second Maya."},
    {"queries": ["we need to choose between managed Postgres and self-hosting, I lean managed", "should we go managed or self-host the database? I am leaning managed"], "tool": "tortoise_write_question", "args": {"options": ["@"], "choice": 0},
     "why": "an OPEN question with options and a preference; `choices` records an arena, not a pending "
            "choice, and has nowhere to put `choice`. The closest pair on the surface."},
    {"queries": ["Daniel signed off on the pricing claims this morning, record the approval", "log that Daniel approved those claims today"], "tool": "tortoise_record_decision", "args": {"approver_id": "@", "point_ids": ["@"], "decision_content": "@"},
     "why": "an APPROVAL with provenance and EP edges; `write_question` leaves it unresolved."},
    {"queries": ["which of the two database options do we prefer, we are still deciding", "keep the open question about Postgres vs self-host, with the two options"], "tool": "tortoise_write_question", "args": {"options": ["@"], "choice": 0},
     "why": "same door as above, second intent — measured twice because it is the one the 28th tool "
            "(`tortoise_choices`, landed 2026-12-08) competes with."},
]

# cluster 2 — FIND: search / list / overview / history
CLUSTER_FIND = [
    {"queries": ["what do we know about enterprise pricing objections", "anything we have on why enterprises push back on price"], "tool": "tortoise_search_knowledge", "args": {"query": "@"},
     "why": "meaning-ranked retrieval; `list_knowledge` browses by kind and takes no text."},
    {"queries": ["show me every decision we have recorded so far", "list all the decisions in here"], "tool": "tortoise_list_knowledge", "args": {"kind": "claim"},
     "why": "an enumeration by kind with no query; `search_knowledge` needs text."},
    {"queries": ["give me the shape of this graph, what kinds are in it and how many", "what is actually in this memory, a census of it"], "tool": "tortoise_graph_overview", "args": {"section": "taxonomy"},
     "why": "the orientation call; `list_knowledge` lists one collection, not the census."},
    {"queries": ["what did we believe about the pricing model back in March 2025", "as of March 2025, what was our position on pricing"], "tool": "tortoise_get_historical_knowledge", "args": {"point_id": "@", "at_date": "2025-03-01"},
     "why": "a point-in-time read walks the CORRECTS chain; search returns CURRENT rows only."},
    {"queries": ["which sources have we registered", "what sources are in the graph"], "tool": "tortoise_list_knowledge", "args": {"kind": "source"},
     "why": "the registered source NODES; `manage_sources` lists configured FEEDS and `graph_overview` "
            "counts. Three doors answer a 'which sources' question and only this one lists the nodes."},
]

# cluster 3 — RELATE: link / walk / suggest / adjust / reach
CLUSTER_RELATE = [
    {"queries": ["connect the pricing decision to the objection it answers", "tie the pricing call to the objection"], "tool": "tortoise_link_entities", "args": {"relation": "IMPL", "from_id": "@", "to_id": "@"},
     "why": "the WRITE of an edge; `review_link_candidates` only suggests one."},
    {"queries": ["are the pricing claim and the churn claim actually connected", "is there a path in the graph from the pricing claim to the churn claim"], "tool": "tortoise_explore_connections", "args": {"node_id": "@", "hops": 2},
     "why": "a walk over EXISTING edges. `check_connection` is the name-trap: it answers what a "
            "CREDENTIAL reaches. The most confusable pair on the surface by name."},
    {"queries": ["what connections do you think we are missing in the pricing area", "suggest links we have not made yet"], "tool": "tortoise_review_link_candidates", "args": {"kind": "connections"},
     "why": "the un-made suggestions, READ-ONLY; `link_entities` would make the edge."},
    {"queries": ["that link is weaker than we assumed, halve its influence", "damp that connection down to half strength"], "tool": "tortoise_adjust_relationship", "args": {"id": "@", "charge": "decrease", "magnitude": "strong", "reason": "@"},
     # ⛔ This reference answer used to be `{"strength": 0.5}`. That number is still
     # a HALVING under the deprecated alias (a legacy `strength` is a dampening
     # amount, so 0.5 → `decrease` x `strong` = x0.50), but the reference answer
     # belongs on the spelling the door TEACHES: the closed pair says "half"
     # directly, and it is the one an agent should reach for.
     "why": "the closed pair IS this door's job (`charge='decrease'` x `magnitude='strong'` = x0.50, half the influence); the deprecated numeric `strength=` is a dampening amount (it lowers relevance, never boosts) and is not how this is declared. Annotating the four dimensions is the other arm."},
    {"queries": ["what does this API key have access to", "which graphs and scopes does that credential reach"], "tool": "tortoise_check_connection", "args": {"key_id": "@"},
     "why": "credential reach; the graph-walk is `explore_connections`. Same word, different noun."},
]

# cluster 4 — SOURCE: configure / declare / trust
CLUSTER_SOURCE = [
    {"queries": ["turn off the GitHub issues sync for this team", "stop pulling in GitHub issues"], "tool": "tortoise_manage_sources", "args": {"action": "disable", "source": "github_issues"},
     "why": "a CONFIGURED feed's intent flag; `register_source` declares a node, it does not toggle a feed."},
    {"queries": ["we started reading https://acme.example/blog, add it as a source", "https://acme.example/blog is a new place we get information from"], "tool": "tortoise_register_source", "args": {"url": "https://acme.example/blog"},
     "why": "declaring a Source node (the URL is its identity); `manage_source_trust` only grades one."},
    {"queries": ["that blog is pretty solid, treat it as tier 2", "I trust https://acme.example/blog about as much as our tier-2 sources"], "tool": "tortoise_manage_source_trust", "args": {"url": "https://acme.example/blog", "tier": "T2"},
     "why": "the trust WRITE on an existing source; `register_source`'s `tier=` is only a first-write override."},
]

CONFUSABLE = CLUSTER_WRITE + CLUSTER_FIND + CLUSTER_RELATE + CLUSTER_SOURCE

#: The confusable band, by cluster. `run.py` scores and renders each one separately:
#: averaging 19 items into one denominator is why this eval's own finding
#: (`write_question` -> `tortoise_choices`) had to be recovered from raw `--json` rather
#: than read off the table — a whole 5-item cluster collapsing is a -5 move, inside the
#: run-to-run spread. `run.py --check` asserts these tile `CONFUSABLE` exactly.
CLUSTERS = {
    "write": CLUSTER_WRITE,
    "find": CLUSTER_FIND,
    "relate": CLUSTER_RELATE,
    "source": CLUSTER_SOURCE,
}

# --- the aggregate condition ---------------------------------------------------
# FIXED and held constant across every variant, so a difference between runs is OUR
# change and not the distractors. Drawn from servers a user plausibly runs alongside us
# (github / slack / filesystem / postgres / notion / linear / sentry / browser / a
# memory server). ⛔ They deliberately INCLUDE `search_*`, `list_*`, `create_*`,
# `update_*` and `memory_*` shapes: that is the honest condition, because those are the
# verbs every other server publishes, and a set of `zz_storage_*` names would measure
# nothing. Hand-written to those servers' published tool lists, one line each; they are
# NOT imported from anywhere and never change.
DISTRACTORS = [
    ("slack_search_messages", "Search messages across the workspace by text, channel or date range."),
    ("slack_list_channels", "List public and private channels this token can see."),
    ("slack_post_message", "Send a message to a channel or a thread."),
    ("slack_update_message", "Edit the text of a message this app posted."),
    ("slack_get_thread", "Fetch every reply in one thread, oldest first."),
    ("github_search_issues", "Search issues and pull requests by keywords, state, label or author."),
    ("github_list_issues", "List issues in a repository, newest first, filtered by state."),
    ("github_create_issue", "Open a new issue in a repository with a title and body."),
    ("github_update_issue", "Change an issue's title, body, labels or assignees."),
    ("github_get_file", "Read one file's contents at a ref."),
    ("github_list_commits", "List commits on a branch, with message and author."),
    ("git_create_commit", "Commit staged changes with a message onto the current branch."),
    ("filesystem_read_file", "Read the UTF-8 contents of a file at an absolute path."),
    ("filesystem_write_file", "Create or overwrite a file with the given content."),
    ("filesystem_list_directory", "List the entries of a directory, one level deep."),
    ("filesystem_search_files", "Find files by glob pattern beneath a directory."),
    ("postgres_query", "Run a read-only SQL query and return the rows."),
    ("postgres_list_tables", "List the tables and views in the connected schema."),
    ("postgres_describe_table", "Return the columns, types and indexes of one table."),
    ("notion_search", "Search pages and databases shared with this integration."),
    ("notion_list_pages", "List the pages under a parent page or database."),
    ("notion_create_page", "Create a page with properties and an initial body."),
    ("linear_search_issues", "Search Linear issues by text, team, cycle or assignee."),
    ("linear_create_issue", "File a new issue on a team with a title and estimate."),
    ("sentry_list_issues", "List unresolved Sentry issues for a project."),
    ("sentry_get_event", "Fetch one event's stack trace and breadcrumbs by event id."),
    ("browser_navigate", "Open a URL in the browser and return the page title."),
    ("browser_snapshot", "Capture an accessibility snapshot of the current page."),
    ("memory_store", "Store a short fact in long-term memory for later recall."),
    ("memory_recall", "Recall stored facts that are semantically related to a query."),
]

# --- the CLUSTER projection — a MERGED surface (#15521) --------------------------
# ⛔ THIS CHANGES NO PRODUCT SURFACE. Like `shorten()`, it is a PROJECTION of the catalogue
# this eval feeds the model; making `tool_registry.py` match needs the owner (#4282).
# The four clusters collapse to ONE door each taking an `op` — 19 member doors become 4 and
# the other 9 stay, so a merged surface is 13 doors. The ADVERTISED catalogue AND the case
# expectations go through this same map, so a merged run is scored on what it was shown.
CLUSTER_DOORS = {"write": "tortoise_write", "find": "tortoise_find",
                 "relate": "tortoise_relate", "source": "tortoise_source"}

#: The member doors of each cluster. The op IS the member's own verb, so `OPS` is derived
#: rather than retyped — there is no second list that can drift from the cluster membership.
CLUSTER_MEMBERS = {
    "write": ("create_entity", "update_knowledge", "write_question", "record_decision",
              "supersede_knowledge"),
    "find": ("search_knowledge", "list_knowledge", "graph_overview",
             "get_historical_knowledge"),
    "relate": ("link_entities", "explore_connections", "review_link_candidates",
               "adjust_relationship", "check_connection", "approve_merge"),
    "source": ("manage_sources", "register_source", "manage_source_trust",
               "index_sources_from_directory"),
}

#: member door -> (cluster, op); `run.py --check` asserts this tiles the case set exactly.
OPS = {f"tortoise_{op}": (cluster, op)
       for cluster, ops in CLUSTER_MEMBERS.items() for op in ops}

#: TWO merged wordings, because the question is not the count but the TEXT. `projected` is
#: what a mechanical merge yields (a lead plus the op list); `authored` is what a real merge
#: would NEED — one line per op naming what separates it from its sibling.
CLUSTER_DESC = {
    "projected": {
        "write": "Write to the knowledge graph. op selects: create_entity | update_knowledge | "
                 "write_question | record_decision | supersede_knowledge. Returns the node.",
        "find": "Read from the knowledge graph. op selects: search_knowledge | list_knowledge | "
                "graph_overview | get_historical_knowledge. Returns results.",
        "relate": "Work with the links between nodes. op selects: link_entities | "
                  "explore_connections | review_link_candidates | adjust_relationship | "
                  "check_connection | approve_merge. Returns the edge or its neighbours.",
        "source": "Work with sources. op selects: manage_sources | register_source | "
                  "manage_source_trust | index_sources_from_directory. Returns the source.",
    },
    "authored": {
        "write": (
            "Write to the knowledge graph. `op` selects the write:\n"
            "  op=create_entity — a NEW node: type=subject|object|event|document|point|diary; "
            "`props` carries the fields, and a belief is type=point.\n"
            "  op=update_knowledge — change fields on an EXISTING node (props), annotate a link "
            "(annotation={bias,precision,consistency,directness}), or RETRACT it "
            "(invalid_at=/valid_until=). Not for making a new node.\n"
            "  op=write_question — file an OPEN question with options= and a preferred choice=; "
            "not a decision and not a set of alternatives.\n"
            "  op=record_decision — record that a question was RESOLVED, with the approver and "
            "the approved claims.\n"
            "  op=supersede_knowledge — replace a node with a successor and KEEP the old one "
            "(old_id, new_id); history is preserved, unlike a retraction.\n"
            "Returns the node plus any nudges/advisories."),
        "find": (
            "Read from the knowledge graph. `op` selects the read:\n"
            "  op=search_knowledge — find by TEXT (query=), meaning-ranked; mode= selects the "
            "full-text, tag, session and entry-point arms.\n"
            "  op=list_knowledge — browse one COLLECTION by kind= (claim|source|batch|namespace|"
            "topic|diary); takes no query.\n"
            "  op=graph_overview — the orientation call: what kinds are in this graph and how "
            "many (section=).\n"
            "  op=get_historical_knowledge — what was TRUE at a date (point_id, at_date): walks "
            "the CORRECTS chain, so it returns superseded rows a search will not.\n"
            "Returns results/total/hasMore for the search and list arms."),
        "relate": (
            "Work with the LINKS between nodes. `op` selects:\n"
            "  op=link_entities — WRITE an edge between two nodes; relation= decides which "
            "writer (IMPL/NAND, supports/refutes, wasDerivedFrom, references).\n"
            "  op=explore_connections — walk the EXISTING edges outward from a node (node_id=, "
            "hops=); this is the graph-path read.\n"
            "  op=review_link_candidates — connections found but NOT made, read-only (kind=).\n"
            "  op=adjust_relationship — damp (or boost) an existing edge: reason= with "
            "charge='decrease'|'increase' and magnitude='slight'|'moderate'|'strong'|'decisive' "
            "— or the DEPRECATED numeric strength= (a 0-1 dampening amount: it LOWERS "
            "relevance and never boosts); or annotate it.\n"
            "  op=check_connection — what a CREDENTIAL reaches (key_id=): graph, scopes, "
            "delegation. Not a graph walk.\n"
            "  op=approve_merge — act on a dedup/temporal candidate (candidate_id=, "
            "action=merge|reject).\n"
            "Returns the edge, the neighbours, or the review outcome."),
        "source": (
            "Work with sources — the places knowledge came from. `op` selects:\n"
            "  op=manage_sources — configure the FEEDS we read from (action=list|enable|disable, "
            "source=github_issues|github_documents|agent_sessions).\n"
            "  op=register_source — DECLARE a source exists; the URL is its identity (url=, "
            "tier=).\n"
            "  op=manage_source_trust — grade an EXISTING source (url= with tier=, or score= "
            "with assessor= and rationale=).\n"
            "  op=index_sources_from_directory — register a directory's files as sources "
            "(directory=); NOTHING is extracted.\n"
            "Returns the source, its state, or the honest indexing summary."),
    },
}
