# `mcp-surface/` — does every tool answer what its contract states?

The surface is settled at 28 tools — 23 proposed at the owner's 2026-09-18 approval
(`pr=4120`), a target of 26 at the 2026-09-22 amendment, 27 since the 2026-10-17
`#3540` amendment, and 28 since the 2026-12-07 amendment that registered
`tortoise_choices` (#15195, landed in #15540) (`docs/product/canonical-mcp-tools.md:22` states the 27/26 pair and
owns the change; its `:32` records that "the **23** is this list's own proposal count;
the **MCP target was 26 at that ruling**", i.e. at the 09-22 amendment, not at the
09-18 approval). `cases.py`
is **one line per tool**: a valid request, and the answer field(s) that prove it
worked. `tests/test_mcp_surface_eval.py` drives every line over the authenticated
transport against the existing seeded fixture (`test_13036_capstone_v2.py` — reused,
not rebuilt) and asserts each `expect`; a live tool with no line fails the suite.

```bash
uv run python tools/test_lane.py run -- tests/test_mcp_surface_eval.py -q
```

A failure names the tool, and means one of two things: **the tool stopped answering
what its contract states**, or **the contract changed** and the line is stale — the
line's `why` says which. It is not a transport verdict: a refusal is a valid answer,
and for the three HTTP-excluded tools the refusal (`-32004`) *is* the contract.

This is a pass/fail contract table, not a labelled judgement set — no bands, no
weights, no `arguable` cases (the deviation from `evals/README.md`'s conventions is
deliberate; see the amendment on #13036, 2026-12-06).
