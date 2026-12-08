---
title: "#11609 — the three structural blockers that hold twelve protected doors"
type: engineering
domain: platform
doc_status: live
created: 2026-11-18
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, MCP tool surface
aboutObjects: "#11609, TOOL_REGISTRY, PROTECTED, NO_CONTAINER_YET, FastAPIRouterAdapter, tools/bridge_table.py, mcp_server.py"
---

# #11609 — the three structural blockers that hold twelve protected doors

**Status:** PLAN + PIN. Nothing in this change retires a door or alters a wire shape.

> ## ⛔ SUPERSEDED IN PART — #11609 lane P11 (2026-11-25)
>
> The nine envelope doors **have retired**, and they retired WITHOUT the approval gate
> §2.1 describes — because the gate was written for a step that turned out not to be
> necessary. Read §2.1's Decision as *one route that was considered*, not the route taken.
>
> §2.1 chose the union `list[dict] | dict` and named its cost precisely: it RE-WRAPS every
> already-dict arm of six live tools (§1.3's heterogeneity is the reason), so it is a
> customer-visible `structuredContent` change needing Daniel's approval. That cost is real
> and it is unchanged — but it is the cost of the UNION, not of the envelope.
>
> This document's own §1.1 already records the other route: *"a container may also build
> the same `ToolResult` by hand"*. `_row_section_envelope` is that route, already shipped
> for `tortoise_graph_overview` (#10085), and §1.6 measures it as wire-equivalent to a
> declared wrap annotation. Applied at a container boundary it wraps a **LIST** and returns
> a **MAPPING** untouched — so the list arms ship the retired door's own bytes, every
> existing dict arm keeps its shape, and no customer-visible re-wrap occurs. Lane P11
> applied it to `search_knowledge`, `list_knowledge`, `check_confidence` and
> `explore_connections` and retired all nine doors forward.
>
> What this changes below:
>
> - §2.1's decision stands as a RECORD and is **not** reversed: the union remains available
>   if a paged arm ever needs a declared `anyOf`. Nothing in the tree annotates a container.
> - §2.3 (`query`) and §1.4 (`org_create`, `ingest`) were UNCHANGED **at that lane**, and
>   those three were the only doors left off the target then. ⛔ **ALL THREE HAVE SINCE
>   LANDED, and the surface is now exactly the owner's target — **28** MCP tools / 40 SDK
>   methods (27 when this was written; #15540 registered the 28th door, 2026-12-07)**: `query` and `org_create` in #11609 lane P12, and the last one, `ingest`, in
>   **#14919** — where the destination was BUILT (`POST /v1/graphs/{graph_id}/ingest`), its
>   caller MOVED onto it, and the door ARCHIVED. Read §1.4 and §2.3 as the records of how
>   each was cleared, not as open work.
> - §4's S1/S2 are **DONE** by the mechanism above; S3 landed in P6; S4 and S5 remain.
> - The `#8482` failure-channel finding in §1.6 stands and is why the failure half of the
>   old reason was reported false before it was acted on. The success half is now pinned on
>   the wire by
>   `tests/test_11609_read_containers.py::TestTheContainersCarryTheEnvelope`, so removing
>   `_row_section_envelope` reds instead of silently un-enveloping a container.
**Lane:** P4 (`feat/11609-p4-envelope-and-routes`).
**Authority for the population:** `tests/test_11609_door_retirement.py` (`PROTECTED`, `NO_CONTAINER_YET`).

The twelve doors this document is about are the ones `PROTECTED` holds for a **structural**
reason rather than a missing arm:

| # | reason class | doors |
|---|---|---|
| 1 | `-> list[dict]` wrap envelope (#8482) — **8 envelope-only**, plus `search` (row 2) = **9** | `search_sessions`, `suggest_entry_points`, `list_batches`, `list_namespaces`, `diary_read`, `expand_relationships`, `check_structure`, `calibrate_summary` |
| 2 | `rest_spec` — *recorded* as "the registry row IS the REST route" — **3**, of which 2 are non-envelope | `issue_insight`, `session_context`, `search` |
| 3 | the paged destination of two already-retired pointers — **1** | `query` |

**9 + 3 + 1 − 1 = 12** distinct names. The rows above state the reasons **as recorded**, and
`tortoise_search` is the `− 1`: it is recorded under reasons 1 and 2 at once (it is
`list[dict]` *and* it carries a `rest_spec`), so it appears in two rows and is counted once.
§1.5 shows the **second** of those two recorded reasons is stale — `search` is held by the
envelope alone — and that changes no row here: a stale reason is reported there, never quietly
retired from the count. S1 unblocks the 9, and §4's `12 → 3` follows from that count.

⛔ **The `PROTECTED` size is 12 — the count `main` itself asserts.** Two retirements moved it,
and both are on `main`: `#13556` (`#11609` lane P1) retired `tortoise_create_point` and
`tortoise_diary_write`, and `#13550` (lane P2) retired `tortoise_compute_confidence` and
`tortoise_recall`. The authority file this document reasons about therefore holds **12** on the
tree that carries this change — `tests/test_11609_door_retirement.py:638` is
`assert len(PROTECTED) == 12`, over a dict that holds 8 envelope + 3 `rest_spec` + 1 paged
(`:200-223`). The twelve doors this document is about are untouched by either retirement (none
of the four was a structural blocker), so the 9 / 3 / 1 split and `− 1` are unchanged; only the
total and the derived arithmetic below move. Writing 14 or 16 here would be honest at this
branch's base and FALSE the moment `main` is merged, which is why the figures are stated once,
against the tree that will carry them (re-measured on this branch's base, `origin/main` at
`66ddcf305a` — twelve commits after `#13550` landed at `2c1065a52e`, and again at `b29049b303`
nine after: `PROTECTED` is still 12).

⛔ **Reason 2 is FALSE on `main`** and that is this lane's headline finding: no REST route is
derived from a registry row (§1.5), so retiring those names deletes no route. `issue_insight`
and `session_context` are therefore **not blocked at all**, and `search` is held only by the
envelope. The names stay in `PROTECTED` — a stale reason is a reason to report and
re-decide, never to retire quietly.
There is no "no arm on the container" residue left to account for: `#13556` retired
`create_point` / `diary_write` and `#13550` retired `compute_confidence` / `recall`, so that
class is **empty** on `main` (its own comment records it, `:216-222`). The
`NO_CONTAINER_YET` population was separate — nine doors when this lane measured it, **zero
since #14919 archived the last one** — and is measured in §1.4 because the brief asks for it;
it was never `PROTECTED` and is not part of the count above.

---

## 1. What was measured (not argued)

### 1.1 The #8482 envelope — question (a)

The envelope is **not added by FastMCP for a tool whose ANNOTATION does not declare one**. It
derives the wrap from the return annotation (a container may also build the same `ToolResult`
by hand — see the note under the probe table, `_row_section_envelope`).
Two independent reads agree — the pinned FastMCP source and a live probe.

`fastmcp` is a **pinned dependency**, not vendored — the requirement is declared once,
in the root `pyproject.toml` (`uv.lock` and the generated `requirements.txt` are
derived from it) — so a line-numbered citation drifts on every bump. Cite the METHOD,
not the line: `fastmcp.tools.base.Tool.convert_result`. The wrap-selection BLOCK
quoted below is the same CODE in the 3.x and 4.x sources — only its address moved
(`:357-369` under fastmcp 3, `:537-549` under 4.2.6) — and the quote drops each
source's two explanatory comments while adding `# <-` annotations of this note's
own, so it is NOT byte-identical to either. That address drift is what this note
exists to stop repeating — ⛔ the METHOD around it is NOT identical either (4.x adds
the `is_content_result` computation and the prefab passthrough), so cite the method
and quote the block, never claim the method is unchanged:

```python
if self.output_schema is None:            # <- `-> Any` lands here
    if isinstance(structured, dict):
        return ToolResult(content=content, structured_content=structured)
    return ToolResult(content=content)    # <- a LIST returns NO structured_content
wrap_result = self.output_schema.get("x-fastmcp-wrap-result")
return ToolResult(
    content=content,
    structured_content={"result": structured} if wrap_result else structured,
    meta={"fastmcp": {"wrap_result": True}} if wrap_result else None,
)
```

Probe (`FastMCP("p").add_tool` + `call_tool`, a fake arm returning a list and a paginated dict):

| annotation | advertised `output_schema` | `structuredContent`, list arm | `structuredContent`, dict arm | `result.meta` (wire `_meta`) |
|---|---|---|---|---|
| `typing.Any` (**the containers today**) | `null` | **absent** | the dict itself | `null` |
| `object` | `{result:{}, required:["result"], x-fastmcp-wrap-result:true}` | `{"result":[…]}` | `{"result":{…}}` | `{"fastmcp":{"wrap_result":true}}` |
| `list[dict]` (**the doors**) | `{result:{type:array}, required:["result"], x-fastmcp-wrap-result:true}` | `{"result":[…]}` | `{"result":{…}}` | `{"fastmcp":{"wrap_result":true}}` |
| `list[dict] \| dict` (`tortoise_query`) | `{result:{anyOf:[array,object]}, required:["result"], x-fastmcp-wrap-result:true}` | `{"result":[…]}` | `{"result":{…}}` | `{"fastmcp":{"wrap_result":true}}` |
| `dict` | object schema, **no** wrap marker | **raises** `structured_content must be a dict or None` | the dict itself | `null` |

⛔ The `typing.Any` row is the FastMCP **CONTRACT**, measured on a synthetic tool with an
`Any` annotation — it is not a claim about each container's body. One of S1's six already
ships the envelope AND the marker by hand: `tortoise_graph_overview`'s row-section arms go
through `_row_section_envelope` (its `meta={"fastmcp": {"wrap_result": true}}` marker, #10085) and
return `{"result": […]}` with `_meta={"fastmcp": {"wrap_result": true}}` (measured at
this head). So for that tool the marker is not a delta, and §1.2's "no envelope in the
advertised schema" is about the ADVERTISED schema, not an unwrapped body.

**Answer to (a).** The envelope adds exactly **four** wire facts: (i) `structuredContent`
becomes `{"result": <value>}`, (ii) `result` is in `required`, (iii) where a **wrapped**
annotation declares one, `result` also carries a `type` — `array` for `list[dict]`, and
NOTHING for the `object`-annotated form, whose `result` is `{}` (the `type: object` in that
schema — which the table's compressed rendering omits — is the schema's own top level, not
`result`'s), and (iv) a wrapped result stamps the `_meta` marker
`{"fastmcp":{"wrap_result":true}}`, where the arms S1 would change stamp **no `_meta`**
(`Tool.convert_result`'s `meta=` argument — the same method cited above, not a line; both
arms probed, `test_a_wrapped_result_also_stamps_the_meta_marker`).
⛔ Not a universal "the containers stamp none": `tortoise_graph_overview`'s row-section
arms already stamp it by hand (`_row_section_envelope`, #10085),
so THIS fact's delta is its dict arms plus the other five containers — not the
marker itself. (§1.2 qualifies the same way: advertised schema only.)
A UNION declares `anyOf` and no `type` regardless of its
members (`list[dict] | dict` and `dict | bool` alike), and `object` declares `{}` and no
`type` — which is precisely why `_violates_wrap_envelope` is type-blind for both. A container
**can** return a pageable shape
while preserving the envelope — `list[dict] | dict` does it, which is the shape
`tortoise_query` has shipped since #11057 — **but no annotation can preserve the envelope
without re-wrapping the payload**, because the wrap is selected by the annotation and not by
the call. `-> dict` is not an option: it deletes the wrap marker and then *refuses* a list
return in FastMCP's result validation (measured).

Two consequences the decision turns on:

- `tortoise/mcp_server.py:2118` `_violates_wrap_envelope` treats a **missing `result`** as a
  violation for *every* wrap envelope, including `anyOf` — so a union keeps the wait-bound
  refusal repair.
- A dict `result` is a violation only under a **declared scalar/array `type`**: five of
  the six `_WRAP_ENVELOPE_TYPE_CHECKS` members (`array`, `string`, `boolean`, `number`,
  `integer`). The sixth, `object`, *expects* a dict, so a dict `result` is admissible there
  too — as it is under `anyOf` or an undeclared `type` (`:2144-2150`). So under a union, a
  `_safe` failure payload **stops** being repaired by #8482 and is left to **#11153**
  (`_payload_refusal_result`, defined `:2420`, applied `:3290`), which flips `isError` and
  keeps the payload byte-identical. That is the protocol-correct verdict channel
  (`isError` is the only failure signal uniform across clients), but it is *weaker* than the
  array envelope, which makes the failure unreadable as data at all.

### 1.2 The population, measured

Envelope doors — the 8 envelope-only ones, all confirmed `list[dict]` today (`search`, the
ninth, is in the `rest_spec` table below because it carries both reasons):

```text
tortoise_search_sessions        mcp_server.py:7085
tortoise_suggest_entry_points   mcp_server.py:5403
tortoise_list_batches           mcp_server.py:5274
tortoise_list_namespaces        mcp_server.py:5263
tortoise_diary_read             mcp_server.py:6267
tortoise_expand_relationships   mcp_server.py:5536
tortoise_check_structure        mcp_server.py:5215
tortoise_calibrate_summary      mcp_server.py:5744
```

`rest_spec` doors — the row and the route it **nominally** owns (it does not serve it; §1.5):

```text
tortoise_search          tool_registry.py:518   GET /v1/search         (also list[dict] -> both reasons)
tortoise_session_context tool_registry.py:994   GET /v1/context        (-> dict)
tortoise_issue_insight   tool_registry.py:1054  GET /v1/issue-insight  (-> dict)
```

Paged destination: `tortoise_query`, `archive/mcp-tools/b12-last-three/tortoise_query.py:67`, `-> list[dict] | dict` — the only
container-shaped door on main at that measurement, and it already carried a pageable union.

Containers, measured: the **advertised (registry)** tools whose `output_schema` is `None` —
`get_entity`, `graph_overview`, `search_knowledge`, `list_knowledge`, `check_confidence`,
`explore_connections`, `review_link_candidates` — i.e. **no envelope in the advertised
schema** (one of them, `graph_overview`, still ENVELOPES its row-section arms in the body —
see §1.1's table note). (`get_entity`
is a dict-only container and is **not** among S1's six: no envelope door lands on it. Two
retired aliases, `tortoise_overview` and `tortoise_get`, are still served through the
warning shim with `None` schemas and are excluded because they are not advertised tools.)

### 1.3 Why the containers are `Any` — it is not laziness

`TortoiseSDK.list_knowledge` (`sdk.py:31681`) returns **different shapes per `kind`**:

- `claim` → `paginated_query` → `{results, total, hasMore}` (already paged, AIP-158)
- `batch` (no `id`) → `list_batches` → **list**; `batch` with `id` → `list_batch` → dict
- `namespace` → `_list_namespaces()` → **list**
- `diary` → `_diary_read` → **list**
- `source_reliability`, `topic` → dicts

One annotation cannot honestly describe that. That heterogeneity is the real reason the
annotation is `Any`, and it is what makes the re-wrap cost asymmetric.

### 1.4 `NO_CONTAINER_YET` — zero doors, and the last one ARCHIVED

Checked against `TOOL_REGISTRY` **and** `TortoiseSDK` (a retirement pointer must resolve to a
live MCP door, per `TestEveryPointerResolvesInOneHop`):

| door | destination | MCP door live? | SDK method exists? |
|---|---|---|---|
| *(empty)* | — | — | — |

⛔ **THE POPULATION IS ZERO AT THIS HEAD, AND IT IS ZERO AS A MEASURED RESULT** — not because
the section was abandoned. `tortoise_ingest` was the last name in it, and **#14919 cleared it
the hard way**: the destination the owner's ruling wanted was **BUILT**, its only product
caller **MOVED** onto it, and the door was then **ARCHIVED** (removed, not forwarded). Its
archive row is `archive/mcp-tools/b13-last-door/tortoise_ingest.py`.

What #14919 landed, in the order the precondition required:

1. **The route.** `POST /v1/graphs/{graph_id}/ingest` — `hosted_api.py:35454`,
   `async def ingest_graph_bundle(...)` — takes the `bundle` / `granularity` /
   `promotion_policy` triple and calls `TortoiseSDK.write_knowledge_batch`
   (`sdk.py:36342`) — one write implementation, one HTTP destination.
2. **The caller.** `tortoise/curation.py`'s `IngestWriter` lost `TOOL = "tortoise_ingest"`
   and now takes a `write(target_graph, payload)` callable;
   `tools/curate_graph.py:1202` (`def _live_write_bundle`) POSTs to the route, and the
   injection is `tools/curate_graph.py:1870` (`writer=C.IngestWriter(_live_write_bundle),`).
   A refusal still raises `CurationRefused` with `written_keys`, so a mid-run failure is
   still reported as a partial migration rather than a silent one.
3. **The door.** Archived, and the registry row removed — the surface fell 28 → 27 MCP tools,
   the owner's target.

⛔ **The tenant filing was the real work, and it is the reason the route is a design rather
than a wrapper.** A per-graph write must file the Postgres record under the SAME
`(org_id, graph_id)` it wrote (#9188), while `record_tenant_for` reads the CREDENTIAL, not the
target — and `graph_metadata` MINTS a `"default"` SENTINEL in the `graph_id` field that
`record_tenant_for`'s sentinel refusal does **not** catch, because that refusal guards
`default_graph_id` only. So `record_tenant_for({"org_id": "o", "graph_id": "default"}, …)`
yields `("o", "default")` — a pair the record's FK cannot satisfy. The route therefore
resolves the path's graph id to the row's REAL id before filing, and hands the resolved pair
to `_data_sdk`, the single tenancy resolver. The body cannot name a tenant at all: the request
model is `extra="forbid"`, so a `org_id` / `graph` / `tenant` field is a `422`, never a silent
override. `tests/test_14919_rest_ingest.py` pins both halves, and the resolver leg was
**falsified** before it was trusted — with the sentinel passed through instead of resolved,
the tenant test reds.

**History of the table, kept because it is the record of how a held door is retired.** It held
**nine** doors when it was written; two left in #11609 lane P6 and five more in lane P7, each
in the batch that made its reason false:

- `tortoise_delete_point` / `tortoise_delete_entity` shared the `delete_knowledge` row; the
  owner's **#9660** ruling executes that row by KEEPING **one** delete entry and WIDENING it
  (`TortoiseSDK.delete` dispatches by label), so both retired FORWARD into that entry in P6.
- Lane P7 **registered the destinations as MCP doors** and retired each door in the same
  change: `tortoise_delete` → `tortoise_delete_knowledge(...)` (row 18, the target's own
  spelling), `tortoise_create_edge` and `tortoise_create_operator` →
  `tortoise_link_entities(...)` (row 19), `tortoise_events_poll` → `tortoise_poll_events(...)`
  (row 8), and `tortoise_list_graphs` → `tortoise_graph_overview(section="graphs")` (that
  section had dispatched to the same body since #4282).
- `tortoise_org_create` left in lane P12 and was **archived**, not forwarded: tenancy is not on
  the MCP (settled 2026-09-22), the door was already excluded from tenant HTTP, and the
  operation is served by the console path (`POST /internal/provision`) and the approved SDK
  tenancy block (`create_memory_graph`, row 29). Archive:
  `archive/mcp-tools/b12-last-three/tortoise_org_create.py`.
- `tortoise_ingest` left in **#14919** by archive, on the three-step precondition above.

The population is **zero**, pinned by `NO_CONTAINER_YET` in
`tests/test_11609_door_retirement.py` (0 `PROTECTED` + 0 = nothing live off the 27-target) and
by `NO_CONTAINER_DESTINATIONS` in `tests/test_11609_structural_blockers.py`. Both tables are
asserted EMPTY rather than merely allowed to be, so a door quietly returning to either reds
instead of surviving as a comment. What replaced the last name's four measurements is
`TestTheDroppedDoorsDestinationIsMeasured` — the route must exist, must call the approved
`write_knowledge_batch`, the writer must name no tool, the tenant must be target-named, and
the archive row must be readable.

⛔ A retirement pointer inside `TOOL_REGISTRY` must name a live **tool**
(`tools/bridge_table.py`'s `DESTINATION` map is what `_destination()` asserts against), so
"the SDK method exists" never makes a door retirable on its own — which is exactly why this
door is an archive candidate rather than a forward one.

### 1.5 The REST route — question (b)

`tool_registry.py:2391-2403`, `FastAPIRouterAdapter.register_all`:

```python
for entry in registry:
    if entry.rest_spec is None:
        continue                      # <- no row, no route
    handler = handlers.get(entry.name)
    if handler is None:
        continue                      # <- no handler, no route
    self._router.add_api_route(entry.rest_spec.path, handler, methods=[...])
```

**Answer to (b) — and it is NOT the answer the registry's prose gives.**

`register_all` *would* derive every route from a registry row. **But nothing calls it.**
Measured on `main`:

```text
$ rg -n 'FastAPIRouterAdapter' --glob '!.venv/*' .
./tortoise/tool_registry.py:2343:# 9 REST tool-ops classified for the FastAPIRouterAdapter:
./tortoise/tool_registry.py:2367:class FastAPIRouterAdapter:
./tests/test_tool_registry.py:809:class TestFastAPIRouterAdapter:
./tests/test_tool_registry.py:814:        from tortoise.tool_registry import TOOL_REGISTRY, FastAPIRouterAdapter  # noqa: I001
./tests/test_tool_registry.py:818:        adapter = FastAPIRouterAdapter(router)
```

(Excerpt. The print above is the product code plus the test that constructs the adapter. The
full run's remaining hits are in other `docs/…` files, in this document (including its own
frontmatter `aboutObjects:` line) and in the pins themselves — none of them product code. The
per-file counts are deliberately **not** quoted: editing this document changes them, which is
exactly how an earlier revision's numbers went stale between two heads.)

No **product** module instantiates it. The **tests** do, deliberately —
`tests/test_tool_registry.py:818` and this file's own adapter probes,
`test_register_all_would_derive_the_route_from_the_row` and
`test_two_distinct_rows_on_one_path_double_register` (cited by NAME: a line number ROTS —
this passage has now outlived two sets of them). The product has a comment and the
class definition, and nothing else. And `tortoise/hosted_api.py` does not import
`TOOL_REGISTRY` for routes at all (its only registry import is `capability_catalog`, an
unrelated indexer table). The **served** routes are hand-written decorators that call the
**SDK** directly:

| route | where |
|---|---|
| `GET /v1/search` | `hosted_api.py:14927` (+ `selfhost_api.py:366` under the `/v1` prefix) |
| `GET /v1/context` | `hosted_api.py:37761` |
| `GET /v1/issue-insight` | `hosted_api.py:38059` → body calls `sdk.issue_insight(...)` at `:38076` |

⛔ **What the handler BODY does is MEASURED, not cited.** "No route is derived from a row" is
only half of S3's premise; the other half is that retiring the MCP door cannot break the
route, and nothing read the handler body until review round 3 — a handler that called the MCP
tool would have broken a live public route while every pin stayed green.
`tests/test_11609_structural_blockers.py` now holds both halves:
`test_the_serving_handler_reaches_the_sdk_not_the_mcp_door` (the door's MCP name and
`TOOL_REGISTRY` are absent from the serving handler's AST — docstring excluded — and the body
reaches `sdk.<method>`), and `test_the_sdk_edge_reading_is_not_vacuous` (its own falsifier: a
handler that DOES call the door is detected, and the real handler still yields the SDK edge).

So **retiring `tortoise_issue_insight` / `tortoise_session_context` / `tortoise_search`
deletes no REST route.** The coupling the registry records (*"retiring the registry entry
deletes its REST route with it"*) is **aspirational, not real** — the intended-but-unwired
design of #3875, which was **closed 2026-10-02** with the recommendation to *declare and
check* drift rather than derive routes, leaving `FastAPIRouterAdapter` dead code. The same
finding is already recorded at `docs/scoping/2026-09-17-3863-scope-output.md:309`: *"Wrong.
… `FastAPIRouterAdapter` is used only in a test."*

What `rest_spec` actually feeds today: the unwired adapter, `tools/dod_5090_probe.py`'s
reporting (`:8923` builds the `name → rest_spec` map; `:8939-8942` classifies a row without
one as "MCP only (no REST route)" — a fact about the surface, not a route), and comments in
`tools/surface_manifest.py:341` and `config/surface-manifest.yml:98`. **None of them deletes a
route when a row goes.**

⛔ This is a **correction to a recorded reason**, so it is reported and not acted on: the
three names stay in `PROTECTED` until the batch that changes the code moves them, with this
evidence in front of whoever owns that decision. It also means the `rest_spec` half of the
plan is **smaller than the brief assumed — it is not needed at all** (see §2.2).

---

### 1.6 Re-measured at the #11609 lane P7 head — and the step the evidence still refuses

P7 re-ran §1.1's probe set against the merged tree rather than trusting the earlier read.
What it found **confirms the plan and removes one of its two open questions**:

| door (all `-> list[dict]`) | destination | container annotation | container wraps a LIST today? |
|---|---|---|---|
| `tortoise_check_structure` | `graph_overview(section="structure_check")` | `Any` | **yes** — `_row_section_envelope` (#10085) |
| `tortoise_list_namespaces` | `graph_overview(section="namespaces")` | `Any` | **yes** — same seam |
| `tortoise_search` / `_sessions` / `_suggest_entry_points` | `search_knowledge(mode=…)` | `Any` | no |
| `tortoise_list_batches` / `tortoise_diary_read` | `list_knowledge(kind=…)` | `Any` | no |
| `tortoise_expand_relationships` | `explore_connections(…)` | `Any` | no |
| `tortoise_calibrate_summary` | `check_confidence(calibrate=True)` | `Any` | no |

Two findings, both load-bearing:

1. **The wrap mechanism is not hypothetical — it already ships.** `_row_section_envelope`
   (`mcp_server.py:8137`) builds exactly what FastMCP builds for a `list[dict]` annotation
   (`content` = compact JSON, `structured_content = {"result": rows}`,
   `_meta = {"fastmcp": {"wrap_result": true}}`), and `tortoise_graph_overview` applies it to
   every row section. So S1's design has a worked, shipped precedent in this file, and the
   two `graph_overview` doors are wire-equivalent **today**.
2. **The #8482 half of every envelope door's reason is already FALSE at this head** — and it
   was false before P7. #11153 (`_payload_refusal_result`, `mcp_server.py:2420`, applied
   `:3290`) flips `isError` for **any** tool whose `_safe` payload is a refusal, whatever its
   annotation, so the failure-channel protection the array envelope was retained for is now
   provided independently of the annotation. What remains is the **success** shape: a `-> Any`
   container returning a list ships a bare text block with NO `structuredContent`
   (fastmcp `Tool.convert_result`, the `Any` row), where the door it replaces ships
   `{"result": [...]}` — the #10085 defect, verbatim.

⛔ **Why the doors still do not retire in THIS batch.** §2.1's decision — the union
`list[dict] | dict` on six live containers — re-wraps the payload of their already-dict arms
(`list_knowledge(kind="claim")` is a container DEFAULT, and its `{results, total, hasMore}` is
what clients read). That is a customer-visible `structuredContent` change on six live tools
and therefore a **surface change requiring Daniel's approval** under the MCP/SDK surface rule.
A lane may not absorb that into a "last mile" retirement batch, and P7 does not: the two
`graph_overview` doors were measured equivalent and the batch that wires the other four
containers is S1, gated on that approval.

## 2. The decision

### 2.1 Envelope doors — declare the list containers `list[dict] | dict`

One design, applied to every list container. It is not invented here: it is
`tortoise_query`'s shipped shape (`archive/mcp-tools/b12-last-three/tortoise_query.py:67`). The property that makes it the
*smallest* change is precise, and it is narrower than "nothing changes": **for the list arms,
the migrated caller's `structuredContent` envelope is byte-identical** — a retiring door was
already `list[dict]`, so it already answered `{"result": [...]}`, and the container's list arm
under the union answers the same bytes. Three things still change for a migrating caller and
are not claimed away: the tool **name**, the argument **names** (the container's `mode=`/
`kind=` discriminator), and the advertised schema (`result` becomes `anyOf[array, object]`).
A fourth is visible only to a client that inspects `_meta`: a wrapped result stamps
`{"fastmcp":{"wrap_result":true}}` where the arms S1 would change stamp none (§1.1(iv)) —
except `tortoise_graph_overview`'s row-section arms, which stamp it by hand today.

Why the alternatives lose:

- **`-> object`** — same envelope, unconstrained `result`; weaker than the union (it does not
  name the array arm) and identical cost. Rejected as strictly less precise.
- **`-> dict`** — no wrap marker at all (so no `result` to declare), and FastMCP's own result
  validation then *refuses* the list arms (measured `ToolError: structured_content must be a
  dict or None`, raised in `ToolResult.__init__` (method, not a line), reached from
  `convert_result`'s wrap selection (the same method cited above, not a line); it is
  FastMCP's refusal, not the Tortoise SDK's). Invalid.
- **Keep the doors live** — settles nothing; the status quo this lane exists to end.
- **A second tool per shape** — forbidden by the brief and by #4282's one-container direction.

**The cost, stated exactly.** The union re-wraps every *already-dict* arm of the six
containers: `structuredContent` goes from `<dict>` to `{"result": <dict>}`. The worst case is
`list_knowledge(kind="claim")` — the container's **default** arm — whose
`{results, total, hasMore}` a client may be reading with `sc["results"]`. That is a
customer-visible `structuredContent` change on six live tools, so it is a **surface change**
and needs Daniel's approval under *MCP/SDK Surface Approval*, not a mechanical lane's
judgement. (It needs no manifest re-cut: `config/surface-manifest.yml` records name /
`sdk_method` / `approval`, never an output schema.)

Failure coverage after the change: the `required: ["result"]` repair still covers the
wait-bound refusal on both arms; dict-arm failures are covered by **#11153**, not #8482. The
plan does **not** claim the array envelope's stronger "unreadable as data" property survives.

### 2.2 `rest_spec` doors — no mechanism is needed; the reason is stale

The smallest change here is **none**. Because no route is derived from the row (§1.5),
retiring `issue_insight` / `session_context` / `search` removes no route, so there is no route
to preserve and no `rest_spec` to re-home. The re-homing step the registry sketches is
unnecessary work built on an unwired adapter.

The consequence is that **two of the twelve doors are not blocked at all**:
`tortoise_issue_insight` and `tortoise_session_context` are held only by a reason that is
false on `main`. They are retirable in the batch that also updates `PROTECTED`; nothing
about them needs a design decision (unlike the envelope doors, which do). `tortoise_search`
remains blocked — by the **envelope**, which is real.

⛔ Not acted on here: `PROTECTED` is a recorded decision, and a stale reason is a reason to
**report and re-decide**, never to retire quietly. The value this lane delivers is that the
next batch no longer has to do work that the tree does not require.

### 2.3 `query` — a re-pointing decision, not this lane's

`query` is not blocked by a shape or a route; it is blocked by being the paged destination of
two **already-retired** pointers (`paginated_query`, `query_points_by_tag`). It retires only
in the batch that re-points those two, which is a migration decision (and it is one of the two
union envelopes the #8482 shrinkage floor measures). Left untouched **by this lane** — and
⛔ **CLEARED SINCE, in #11609 lane P12**: the pointers were re-pointed onto
`tortoise_search_knowledge`'s `mode=full_text` / `mode=tag` arms and the door was ARCHIVED
(`archive/mcp-tools/b12-last-three/`), pinned at the destination by
`tests/test_11609_p12_query_destination.py`. This section is the record of why it could not be
done here, not an open item.

---

## 3. What this change implements

**Nothing that alters a wire shape, a route, or a door.** The evidence does not support a
mechanical step:

- the envelope half needs a `structuredContent` change on six live tools ⇒ approval;
- the route half needs **no change at all** — the coupling it was written against does not
  exist (§1.5), which is a finding to report, not a change to make;
- all seven `NO_CONTAINER_YET` destinations are still not MCP doors ⇒ nothing to unblock.

What **is** implemented is the executable pin the plan rests on —
`tests/test_11609_structural_blockers.py` — so that the blockers, the cost and the route
coupling cannot rot, and so the next lane cannot repeat the one move that looks free and is
not: annotating a container and shipping a silent re-wrap. What it does **not** pin is
listed in its own header, deliberately, rather than left to be inferred.

### The external leg, and what it changed

Research rung 2 (`web_search` / `sonar`) was unavailable on this box (no `PERPLEXITY_API_KEY`;
the `brave-search` MCP closed the connection twice), so primary sources were fetched directly:

- **MCP pagination** (`modelcontextprotocol.io/specification/2025-06-18/server/utilities/pagination`)
  is **cursor-based**: the page of results stays a plain array and `nextCursor` is a **sibling**
  field — not a wrapper object — and the protocol applies it to `*/list` operations, **not** to
  `tools/call`. So there is no MCP-native "paged envelope" for a tool result: the `tools/call`
  result is *already* a wrapper (`content` / `structuredContent` / `_meta`), which is why this
tree's established out-of-band channel is `_meta` (`_SCHEMA_ERROR_META_KEY`, `mcp_server.py:2012`).
- **Gateway Routing** (`learn.microsoft.com/azure/architecture/patterns/gateway-routing`):
  *"If a service is consolidated, decomposed or replaced, the client doesn't necessarily
  require updating… only the routing changes."* — the canonical shape for keeping a REST route
  alive when the abstraction behind it moves.

The first citation is what rules out a *wrapper* as the answer and why the union, not a
paged object, is the shape that keeps the envelope. The second describes the mechanism the
registry **intended** to have — and measurement showed this tree never wired it (§1.5), which
is the finding that removed three steps from the plan.

**P7 addendum — the same two questions, against the normative sources.** The search rung named
by this lane's brief (rung 2, `web_search`/`sonar`) is **not provisioned on this box**
(`PERPLEXITY_API_KEY` unset) and the `brave-search` MCP closed the connection on load, so the
primary documents were fetched directly (`web_fetch`). Naming the rung: **rung 2 unavailable;
primary-source fetch used instead**, which is the stronger citation for a normative claim.

- **AIP-158 (Pagination)** — *"Response messages for collections should define a string
  `next_page_token` field… The field containing pagination results should be the first field in
  the message"*, and *"RPCs returning collections of data must provide pagination **at the
  outset** — it is a backwards-incompatible change to add pagination to an existing method."*
  Two consequences for S1: a paged collection is an **OBJECT with a repeated field plus a
  token**, never a bare array — which is `list[dict] | dict`'s dict arm, not a second tool —
  and paging must not be bolted on later, so the envelope must be settled BEFORE the doors
  retire rather than after. This is the citation that makes S1 a prerequisite and not a
  cleanup.
- **AIP-180 (Backwards compatibility)** — *"APIs are fundamentally contracts with users"*, with
  three separate compatibilities (**source**, **wire**, **semantic**) that a service change
  must not break, and an explicit warning that adding pagination after the fact is dangerous
  because *"older clients will incorrectly assume all results were returned"*. This is the
  principle behind §1.5's route finding: the **route** is the contract and the writer beneath
  it may move, which is why retiring a registry ROW deletes nothing on the wire — and why a
  route may not be re-pointed to a narrower answer without a versioned decision.

---

## 4. The ordered steps that remain, and the doors each unblocks

| step | change | unblocks | gate |
|---|---|---|---|
| **S1** | `list[dict] \| dict` on `tortoise_list_knowledge`, `tortoise_search_knowledge`, `tortoise_graph_overview`, `tortoise_check_confidence`, `tortoise_explore_connections`, `tortoise_review_link_candidates` | `search_sessions`, `suggest_entry_points`, `list_batches`, `list_namespaces`, `diary_read`, `expand_relationships`, `check_structure`, `calibrate_summary`, **and `search`** (**9**) | **Daniel** — `structuredContent` re-wrap on 6 live tools |
| **S2** | retire those 9 in S1's batch; move them out of `PROTECTED` (10 → 1) in the same change | the 9 above | follows S1 |
| **S3** | **DONE** — `tortoise_issue_insight` and `tortoise_session_context` retired in #11609 lane P6 with **no route work**, on §1.5's measurement | `issue_insight`, `session_context` (**2**) | landed in P6 |
| **S4** | re-point `paginated_query` / `query_points_by_tag`, then retire `query` | `query` (**1**) | migration decision |
| **S5** | **DONE, all seven** — #11609 lane P7 registered `delete_knowledge`, `link_entities`, `poll_events` and `get_historical_knowledge` and retired `delete`, `create_edge`, `create_operator`, `events_poll` and `list_graphs` forward in the same change (§1.4); the last two (`org_create` in lane P12, `ingest` in #14919) had no MCP destination and were ARCHIVED on the preconditions §1.4 names | **7 of 7** | landed in P7 + P12 + #14919 |

Twelve structural doors: **9 in S1/S2** (8 envelope-only + `search`), **2 in S3** (stale
reason, no work), **1 (`query`) in S4**. `NO_CONTAINER_YET` (nine when this plan was written)
was all in S5, and it is now **empty** — #11609 lane P6 retired `delete_point`/`delete_entity`
forward on the #9660 ruling, lane P12 archived `org_create` and `query`, and #14919 archived
`ingest` after building its route (all §1.4). Nothing is retired
by **this** change, and no door is removed from `PROTECTED` — none of S1–S4 is implemented, so
none of the twelve reasons has been *acted on* yet (one has been shown false, and is reported).
