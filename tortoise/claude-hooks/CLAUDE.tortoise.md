# Tortoise memory (add this block to your project's CLAUDE.md)

> Tortoise gives this project persistent, cross-session memory. A memory digest
> is injected at session start (SessionStart hook). Use it when relevant, and
> contribute durable decisions back.

## At session start

- If the injected digest contains relevant prior goals, decisions, or disputes,
  start from them instead of re-deriving.
- When prior goals, decisions, or tradeoffs appear relevant, query Tortoise via
  `mcp__tortoise__tortoise_search(query)` — skip if the task is
  self-contained.

## At session end

- `session-end.sh` (SessionEnd hook) files this session as a memory Event
  **only when capture is explicitly enabled** — `TORTOISE_CAPTURE=1` (truthy:
  1/true/yes/on). `TORTOISE_API_KEY`/`TORTOISE_API_URL` are the hosted
  credential/endpoint needed to reach the API, NOT a consent signal: exporting
  the key for the MCP `Authorization: Bearer` header does not enable capture
  (#3615). If the hook isn't installed, or capture is off, file durable
  decisions manually via
  `mcp__tortoise__tortoise_admin_tool(name="create_entity", arguments={"type": "event", "props": {"eventKind": "decision"}, ...})` (or the same dispatcher with `type: "point"` for standalone claims/goals).

## While working

- When you make a durable decision (architecture choice, API contract, naming,
  "why X over Y"), file it with `mcp__tortoise__tortoise_admin_tool(name="create_entity", ...)`
  so future sessions inherit the options, evidence, and rationale.
- When you weigh competing alternatives, use `mcp__tortoise__tortoise_read_tool(name="rank_options", ...)`;
  when you record supporting or contradicting evidence, connect entities with
  `mcp__tortoise__tortoise_write_tool(name="link_entities", ...)` so confidence propagates.

## Rules

- Memory is a floor, not a ceiling — always verify against the current codebase
  and context too.
- Keep entries short and self-contained (they'll be injected in future sessions).
- Do NOT file transient state (task progress, TODOs). File durable knowledge.
