"""The MCP v2 surface eval — one line per live Layer 1 tool, asserting the answer.

The owner-approved MCP v2 surface (#17543, AD-6 / AD-6b / AD-6e / AD-6g / AD-6h)
is the 8-tool always-on core:
``tortoise_search``, ``tortoise_get``, ``tortoise_explore``, ``tortoise_ingest``,
``tortoise_discover_tools``, ``tortoise_read_tool``, ``tortoise_write_tool``,
``tortoise_admin_tool``.  Layer 2 atomic domain toolsets are deferred (0 upfront
tokens) and exercised through discovery and the three risk-tier dispatchers.

`args` is a VALID request. `@name@` is a placeholder for a seeded value.
`expect` maps a dotted path into the answer to the value the contract states.
"""

CASES = [
    {
        "tool": "tortoise_search",
        "args": {"query": "A calibrated seeded claim for the confidence arm."},
        "expect": {"results.0.id": "@calibrated@", "results.0.point_kind": "statement"},
        "why": "the best hit is the seeded claim the query restates; plain-English confidence/contentiousness accompany it.",
    },
    {
        "tool": "tortoise_get",
        "args": {"id_or_url": "@claim@", "include_evidence": True},
        "expect": {"id": "@claim@", "content": "The capstone V2 lane proves payloads, not statuses."},
        "why": "fetch by identity returns the claim content, with evidence blocks composed under the visibility scope.",
    },
    {
        "tool": "tortoise_explore",
        "args": {"node_id_or_query": "@claim@", "hops": 1},
        "expect": {"entity.id": "@claim@"},
        "why": "the BFS starts at the requested node and walks the seeded IMPL operator off it.",
    },
    {
        "tool": "tortoise_ingest",
        "args": {"text": "The MCP v2 surface eval wrote this ingest statement."},
        "expect": {"sections": 1},
        "why": "the slim extractor-first core door accepts text and returns a sectioned receipt (or an async job_id when >10s).",
    },
    {
        "tool": "tortoise_discover_tools",
        "args": {"domain": "decide"},
        "expect": {"count": 5},
        "why": "the decide toolset exposes exactly its five atomic tools on demand (0 upfront schema tokens).",
    },
    {
        "tool": "tortoise_read_tool",
        "args": {"name": "graph_overview", "arguments": {"section": "structure_check"}},
        "expect": {"result.0.type": "orphan_use_case", "result.0.id": "@use_case@"},
        "why": "a read-tier deferred tool is dispatched and reports the seeded orphan by rule — and write/admin targets are refused fail-closed.",
    },
    {
        "tool": "tortoise_write_tool",
        "args": {"name": "register_source", "arguments": {"url": "https://example.test/mcp-v2-eval", "sourceKind": "web"}},
        "expect": {"url": "https://example.test/mcp-v2-eval", "sourceKind": "web"},
        "why": "an additive write-tier deferred tool is dispatched; destructive/admin targets are refused fail-closed.",
    },
    {
        "tool": "tortoise_admin_tool",
        "args": {"name": "delete_entity", "arguments": {"id": "@claim2@"}},
        "expect": {"deleted": False, "preview": True, "found": True},
        "why": "an admin-tier deferred delete is a 2-step preview-then-confirm (#9660): the first call changes nothing and returns a short-lived confirmation token.",
    },
]
