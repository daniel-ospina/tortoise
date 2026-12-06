# `mcp-surface/` — does every tool answer what its contract states?

The surface is settled at 27 tools — 26 at the owner's 2026-09-18 ruling (`pr=4120`),
27 since the 2026-10-17 `#3540` amendment (`docs/product/canonical-mcp-tools.md:22`
states both numbers and owns the change). `cases.py`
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
