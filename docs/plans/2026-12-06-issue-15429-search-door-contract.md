<!-- research-path: none (no epic research brief; the research artifact for this plan is the measurement set on https://github.com/daniel-ospina/tortoise/issues/15429) -->

# Search door: give `claim_class` one working spelling, and make the surface/arm parity a measurement

> **For Pi:** Use `executing-plans` to implement this plan task-by-task.

**Goal:** Close the two halves of the search-door contract that the in-flight fix (#15432) structurally cannot reach — `claim_class` is unreachable from every surface, and on `full_text` it silently becomes a Cypher equality against a property that does not exist — then make the parity between served surfaces and honoured arms a **measured** assertion so the class cannot recur.

**Team:** organisation-design-team
**Issue:** #15429 (consolidated; absorbed #9725; #10621 stays open and OUT)
**Tier:** standard (two modules, one schema question, no migration)

**Architecture:** `#15432` already ships the durable half of the mechanism — a table-driven `SEARCH_ARM_ARGUMENTS` and a six-arm refusal guard that inspects argument **names**. Two holes survive it by construction: a name *inside* `**filters` is invisible to that guard, and no served surface declares `claim_class` at all. So this plan does not rebuild a table — it **extends the one that exists**, adds the one filter-key rule the guard cannot express, and converts the parity from a hand-maintained set into an execution-measured assertion.

---

## Preconditions — read before writing a line

0. **⛔ #15432 must be merged (or explicitly superseded) before Task 1 Step 2.** It carries **more than its title says**, and Task 2/6 build on it:
   - the `query` refusal on `full_text`/`tag` (**S1**);
   - `SEARCH_ARM_ARGUMENTS` — all six arms — and the table-driven guard over 18 argument names plus `filters`/`text`/`page` (**S2**);
   - `_drop_vector_props` at `_paginated_query`, the `tag` page, `_diary_read` and the deprecated tag alias (**S5**);
   - `tests/test_15429_search_wire_shape.py` with `test_no_declared_argument_is_silently_dropped_on_any_arm`.
   ⛔ **Do not build a second guard or a second argument table.** Task 2 adds **one entry** to `SEARCH_ARM_ARGUMENTS["hybrid"]`. A parallel table is the defect, not the fix.
   ⚠️ Its body says **`Refs #15429`**, deliberately — merging it must **not** close this issue. Do not restore `Closes`.
1. **No tool is added, removed or renamed.** `uv run python tools/surface-target-check.py` stays at **27 MCP tools / 40 SDK methods**.
2. **⛔ Only ONE MCP door is live.** `tortoise_search` is **retired** (`RETIRED_USE_INSTEAD`), excluded from `TOOL_REGISTRY`, and served only through the `get_tool` warning shim (`mcp_server.py:12205-12207`: `RETIRED — use <use_instead>.`). Same for `tortoise_search_sessions` and `tortoise_query_points_by_tag`. Task 4 therefore touches **`tortoise_search_knowledge` only**; do not widen a retired name.
3. **⛔ The `claim_class` approval question is contested inside this repo — settle it with ONE question before Task 4.** Three artifacts say advertising a parameter on a **served** surface is an MCP/SDK Surface Approval decision: #9725, `config/surface-manifest.yml:446-452` (*"Making it reachable from a served surface … is an MCP/SDK Surface Approval decision"*), and `AGENTS.md` (*"the surface is the contract every agent and customer integration is built on"*). `config/surface-manifest.yml:165-167` records the **contrary** position (*"a parameter on an existing door is neither [adding/removing a tool or a public SDK method]"*, written for the `goalState` re-stamp). Ask Daniel with both citations; record the answer in `docs/product/canonical-mcp-tools.md` (`CONTRIBUTING.md` → "The MCP tool surface and public SDK methods cannot grow by accident"). **Task 2 (the public SDK method's parameter) is the case the file header covers — it may land without approval. Tasks 4 and 5 wait for the answer.** ⛔ Do not let Task 2 land alone and call it done: an SDK parameter no surface can reach *is* S4 again.
4. **⚠️ A parameter addition MOVES the manifest row and requires a re-cut.** `config/surface-manifest.yml:1759-1761` pins `served_from` (a digest of the handler's code object) and `served_attributes` (a hash of `__defaults__`/`__annotations__`), which a new parameter changes — stated at `:153-168` with the `goalState` precedent and **#4192**. Tasks 4/5 therefore require `uv run python tools/surface_manifest.py cut --commit <main sha>` in the same PR. `check` proves the **re-cut**, not the absence of one. **A re-cut is not an approval** (`:165-167`). Row `:446-452` also carries a `claim_class` response entry asserting the parameter is unreachable, which Task 6 must rewrite.

## Integration Surface Map

| Surface | Where | Status | Contract it must satisfy | Test layer |
|---|---|---|---|---|
| SDK `search_knowledge` | `tortoise/sdk.py:31428` (def); guard + table as shipped by #15432 | **live** | `claim_class` is a real parameter forwarded to the hybrid arm; `SEARCH_ARM_ARGUMENTS["hybrid"]` gains it | unit, store-free stub |
| SDK `_tortoise_fts_query` | `tortoise/sdk.py:46850` (private, 37 params) | live (private) | already applies `claim_class` pre-truncation at the `exclude_status` seam and annotates each Point — **the destination; do not change its filter** | unit (existing) |
| `_paginated_query` filter keyspace | `tortoise/sdk.py:~31036-31044` (moves when #15432 lands) | live | a snake_case homonym key must refuse, never become `n.<snake>` | unit |
| `validate_filter_key` | `tortoise/security.py:44` | live | home of the homonym rule; `tests/test_security.py:28-30` must stay green | unit |
| MCP `tortoise_search_knowledge` | `tortoise/mcp_server.py:8112` (20 params) → `search_knowledge`, returns via `_row_section_envelope` | **live (1 of 27)** | + `claim_class`; cannot carry `**filters` — the MCP wrapper refuses `**kwargs` (`:8156-8158`) | handler-boundary unit |
| MCP `tortoise_search` | `tortoise/mcp_server.py:5139` (9 params) → `_tortoise_fts_query` | **RETIRED** — `get_tool` shim only | **do not widen.** Its `use_instead` text already names the live door | — |
| `GET /v1/search` hosted | `tortoise/hosted_api.py:17545-17546` (`q`, `limit`) | live endpoint, **not** an advertised `rest_spec` (only `/v1/points` and `/v1/dream` are) | + `claim_class`; rows already pass through as `dict(r)` | route test |
| `GET /v1/search` selfhost | `tortoise/selfhost_api.py:366`; `_point_out` `:278-287`; `PointResponse` `:92-96` | live endpoint, not advertised | + `claim_class`, **and** the response must be able to *show* it (see Task 5) | route test |
| registry declaration | `tortoise/tool_registry.py:1616` (`surface.search_knowledge`, live), `:497` (`surface.search`, retired) | — | the parity test reads the **live** rows and `SEARCH_ARM_ARGUMENTS`, never the retired one | assertion |

**Journey — "an agent asks a question and can tell what it got":**
1. `search_knowledge(query=…, claim_class="derived")` → **Acceptance:** rows filtered pre-truncation AND annotated → `test_hybrid_honours_claim_class`
2. `search_knowledge(mode="full_text", claim_class="derived")` → **Acceptance:** refuses naming `claim_class=` and `hybrid`; never an empty page because `n.claim_class` matched nothing → `test_full_text_refuses_claim_class`
3. Any SDK caller, `claim_class` passed as a filter instead → **Acceptance:** refuses naming `claimClass` → `test_snake_case_homonym_filter_refuses`
4. `tortoise_search_knowledge(query=…, claim_class="derived")` over MCP → **Acceptance:** the class reaches the accessor, and a returned row carries it → `test_mcp_search_knowledge_forwards_and_shows_claim_class`

**Failure modes:** store down → unchanged (`degraded`/500 arms, untouched). Invalid `claim_class` value → `claim_class.validate` raises the Point vocabulary (`claim_class.py:175`), never a silent miss. An argument the arm cannot honour → refused (already shipped by #15432); this plan must not weaken it.

---

## Task 1: the measurement harness — store-free, all six accessors, transport gate open

**Files:** create `tests/test_15429_search_door_contract.py`

**Step 1: the harness.** Two things are load-bearing and both have bitten a previous cycle:

```python
@pytest.fixture(autouse=True)
def _stdio_transport():
    """`_safe` fails CLOSED when `_transport_mode` is unset (mcp_server.py:4092-4098),
    answering _SafeError — which IS a dict — before any SDK call. Without this every
    handler test measures the auth gate, not the arm. Copy of
    tests/test_11609_p12_query_destination.py:57-69."""
    from tortoise.mcp_auth import _transport_mode
    token = _transport_mode.set("stdio")
    try: yield
    finally: _transport_mode.reset(token)

class RecordingSDK:
    """Records the call each arm ACTUALLY receives — no graph, no container.
    ALL SIX accessors must be present: Task 6 walks every (surface, mode).
    ⛔ And `SEARCH_ARM_ARGUMENTS` must be mirrored: on the post-#15432 tree the guard
    reads `self.SEARCH_ARM_ARGUMENTS`, so a double that omits it dies with
    AttributeError before recording anything. The general rule a double keeps
    re-learning: mirror EVERY class attribute the method reads, not the set that
    existed when the double was written."""
    SEARCH_KNOWLEDGE_MODES = TortoiseSDK.SEARCH_KNOWLEDGE_MODES
    SEARCH_ARM_ARGUMENTS = TortoiseSDK.SEARCH_ARM_ARGUMENTS
    def __init__(self):
        self.calls = []
    def _record(self, name, a, k): self.calls.append((name, a, k)); return []
    def _tortoise_fts_query(self, *a, **k): return self._record("_tortoise_fts_query", a, k)
    def list_knowledge(self, *a, **k):      return self._record("list_knowledge", a, k)
    def _query_points_by_tag(self, *a, **k): return self._record("_query_points_by_tag", a, k)
    def _search_sessions(self, *a, **k):    return self._record("_search_sessions", a, k)
    def _suggest_entry_points(self, *a, **k): return self._record("_suggest_entry_points", a, k)
    def _issue_insight(self, *a, **k):      return self._record("_issue_insight", a, k)

def forwarded(monkeypatch, **kw):
    from tortoise import sdk as sdk_mod
    monkeypatch.setattr(sdk_mod, "_ledger_record", lambda *a, **k: None)
    r = RecordingSDK()
    TortoiseSDK.search_knowledge(r, **kw)
    return r.calls[-1]
```

**Step 2: assert the premise on the POST-#15432 tree.** These are characterisation tests; each asserts the *current* behaviour so Task 2 has a falsifier. ⚠️ Both expectations below are **post-#15432** and were wrong in an earlier draft of this plan — read the mechanism note first.

> **What #15432 does to `claim_class` on its own.** Its guard is `dropped = [name for name, value, default in (<18 names>) if name not in applied and …]`. `claim_class` is **not one of those 18 names**, so the guard never inspects it. On `hybrid` it therefore still arrives inside `**filters`, where the separate rule `if filters and "filters" not in applied` fires — so it is **refused, as `filters`, with the third part pointing at `mode='full_text'`**. Following that advice is the trap: `full_text` forwards `filters`, so `claim_class` becomes `n.claim_class = $claim_class` and the caller gets an authoritative empty page. **After #15432 the only spelling a caller has either refuses with advice that leads to a wrong-empty, or silently matches nothing.** That is the defect Task 2 closes.

```python
def test_premise_hybrid_refuses_claim_class_as_a_filter(monkeypatch):   # S4, post-#15432
    with pytest.raises(ValueError) as e:
        forwarded(monkeypatch, query="x", claim_class="derived")
    assert "filters" in str(e.value)          # refused — but named as the wrong thing

def test_premise_full_text_turns_claim_class_into_a_property(monkeypatch):   # S3
    arm, _, kwargs = forwarded(monkeypatch, mode="full_text", claim_class="derived")
    assert arm == "list_knowledge"
    assert kwargs["claim_class"] == "derived"   # → n.claim_class = $claim_class, which matches nothing
```

**Step 3: run** `uv run python tools/test_lane.py run -- tests/test_15429_search_door_contract.py -v`
**Expected:** both PASS on a tree carrying #15432. Do **not** also assert #15432's S1/S2 behaviour here — those are its tests (`tests/test_15429_search_wire_shape.py`), and duplicating them is the shape `AGENTS.md` → *Tests prove the product works* tells you to avoid.

## Task 2: `claim_class` as a real parameter of the one door (S3, S4 — SDK half)

**Files:** modify `tortoise/sdk.py` — `SEARCH_ARM_ARGUMENTS["hybrid"]` and `search_knowledge`'s signature/hybrid arm; test as above

**Step 1: write the failing tests.**

```python
def test_hybrid_honours_claim_class(monkeypatch):            # S3/S4
    arm, _, kwargs = forwarded(monkeypatch, query="x", claim_class="derived")
    assert arm == "_tortoise_fts_query" and kwargs["claim_class"] == "derived"

def test_claim_class_is_wired_into_both_halves_of_the_guard():
    # BOTH are load-bearing and they are NOT the same fact — see the ⛔ below
    assert "claim_class" in TortoiseSDK.SEARCH_ARM_ARGUMENTS["hybrid"]      # honoured here
    # and the guard's name tuple must carry it too — measured behaviourally by
    # test_every_other_arm_refuses_claim_class, not by reading source text

def test_every_other_arm_refuses_claim_class(monkeypatch):   # S3/S4 — all five, not just full_text
    for mode in ("full_text", "tag", "sessions", "entry_points", "issue_insight"):
        with pytest.raises(ValueError) as e:
            forwarded(monkeypatch, mode=mode, claim_class="derived", **ARM_NEEDS[mode])
        msg = str(e.value)
        assert "claim_class" in msg and "claim_class=" in msg and "hybrid" in msg
```

> `ARM_NEEDS` is **not** a new map — it already exists in `#15432`'s `tests/test_15429_search_wire_shape.py` (one entry per arm: the argument that arm *requires*, e.g. `tag="t"` for `mode="tag"`). Reuse it. Without it, `mode="tag"` raises the arm's own `requires tag=` error and the `"claim_class" in msg` assertion reds on a correct implementation.
> Do **not** replace the behavioural loop above with a source-text check of the guard's name tuple: the tuple is an inline literal inside the method body, so the only way to read it is `inspect.getsource` + regex — a shape-pin of the kind `AGENTS.md` → *Tests prove the product works* says to delete. The five-arm loop measures the same fact through behaviour.

> ⛔ **`SEARCH_ARM_ARGUMENTS` ALONE DOES NOT REFUSE ANYTHING.** #15432's guard is `dropped = [name for name, value, default in (<18 hardcoded names>) if name not in applied and …]` — the arm set is consulted **only for names already in that tuple**. `claim_class` is not in it. So:
> - add `claim_class` to the **guard's name tuple** (18 → 19), or the parameter is silently dropped on the five arms that do not forward it — including the arms Task 2 is supposed to make it *refuse* on;
> - add `claim_class` to **`SEARCH_ARM_ARGUMENTS["hybrid"]`**, or the hybrid arm refuses the very parameter this task adds.
>
> Both, or the change is a regression dressed as a fix. The single falsifier an earlier draft had (`full_text` refuses) would have covered **1 of 5** arms and passed while `sessions`/`entry_points`/`issue_insight` accepted-and-dropped — the exact class this issue exists to close, re-introduced by its own fix.

**Step 2: run** → all three FAIL (`inspect` today: no public SDK method takes `claim_class`).

**Step 3: implement.**
- **Make the guard read ONE source of truth, then add `claim_class` to it.** #15432's guard is inline `(name, value, default)` rows bound to **local variables** inside `search_knowledge`, so the rows themselves cannot be hoisted as-is. Do it in two halves, and **the second must be derived from the first**:
  - `SEARCH_GUARD_ARGUMENTS = ("query", "kind", …, "repo", "filters", "claim_class")` — a **tuple of NAMES** (Task 6 Step 1 tests membership by name; 3-tuples in it make `"claim_class" in guard` False).
  - the guard builds its rows by **iterating that constant** against an explicit `name -> value` map (locals by name), so the list the test reads **is** the list the guard executes.
  ⛔ **Do not keep the rows as a hand-maintained parallel literal.** If the names and the rows are two sources of truth, appending a name to the constant leaves the coverage assertion GREEN while the guard never inspects it — a **false PASS in a gate**, and Step 3's two falsifiers (below) do not catch it because both vary the *handler*, not the constant.
  ⛔ Fold `filters` into the rows while you are here: `("filters", filters, {})` replaces the separate `if filters and "filters" not in applied` clause. Behaviour is identical (an empty dict is the not-set spelling and stays served), and it makes `filters` enumerable by the constant instead of living outside it — which is what makes Task 6 Step 1's coverage check able to see it at all.
- **`SEARCH_ARM_ARGUMENTS["hybrid"]`**: add `"claim_class"`.
- `search_knowledge` signature: add `claim_class: str | None = None` **after `traversal_path`**. ⛔ **Do not validate it here** — `_tortoise_fts_query` already does (`sdk.py:47709-47710`: `if claim_class is not None: claim_class = _claim_class.validate(claim_class)`), and on every non-hybrid arm the guard tuple refuses the argument before the destination is reached. A second validation in `search_knowledge` adds no behaviour and contradicts the "do not touch the destination" rule below.
- `hybrid` arm: pass `claim_class=claim_class` into `self._tortoise_fts_query(...)`. That method **already** applies it at the `exclude_status` seam pre-truncation and annotates every returned Point — **do not add a second filter, and do not touch its body.**
- Do **not** add `claim_class` to the other five arms' sets — for them, being absent from both the tuple's `applied` lookup *and* the arm set is what produces the refusal. ⚠️ Check #15432's third-part text still reads correctly for `claim_class`; if its generic rendering names the destination wrongly (it currently maps unknown `filters` to `full_text`, the trap described in Task 1), extend the clause so the message names `claim_class=` and `mode='hybrid'` explicitly.
- **⛔ Delete the two characterisation tests from Task 1 Step 2** (`test_premise_hybrid_refuses_claim_class_as_a_filter`, `test_premise_full_text_turns_claim_class_into_a_property`). They assert PRE-fix behaviour and would now fail — and the shortest path back to green would be to weaken the guard this task just added. Task 2's own three tests are their replacements. **The file's final state contains no pre-fix characterisation test.**

**Step 4: run** → all three PASS. Then `uv run python tools/test_lane.py run -- tests/test_15429_search_wire_shape.py tests/test_11609_p12_query_destination.py tests/test_11609_read_containers.py -v` — #15432's suites are the regression fence; if a fixture hands `claim_class` to every arm, **fix the fixture, never the refusal**.

## Task 3: a snake_case filter key must never become a Cypher equality (S3)

**Files:** modify `tortoise/security.py:44` (`validate_filter_key`); test as above **and** `tests/test_security.py`

**Step 1: write the failing test at the seam where the rule lives.**

```python
def test_snake_case_homonym_filter_refuses():     # S3
    with pytest.raises(ValueError) as e:
        validate_filter_key("claim_class")
    msg = str(e.value)
    assert "claimClass" in msg        # the wire spelling that works
    assert "claim_class=" in msg      # the fixable third part (#10183)

def test_a_stored_snake_case_filter_still_works():  # the guard must not block these
    for key in ("content_hash", "is_operator"):
        assert validate_filter_key(key) == key
```

> ⚠️ **Test the seam directly.** Do **not** route this through `TortoiseSDK.list_knowledge(...)` with a stub SDK: the real method calls `self._paginated_query`, which calls `self._get_proj()` **before** the filter loop, so a stub either raises `AttributeError` or bypasses the guard entirely.

**Step 2: run** → the first FAILS today (`claim_class` validates and becomes `n.claim_class = $claim_class` → the `#6146` wrong-empty class).

**Step 3: implement** — an **explicit, minimal** homonym map in `security.py`, after the reserved-key check:

```python
_FILTER_KEY_HOMONYMS = {"claim_class": "claimClass"}   # snake_case caller spelling -> wire property
```

The refusal names the argument, the wire spelling, and the parameter that expresses it. Grow this map only from a **measurement** that a key is refused-worthy *and* genuinely absent under its own spelling.

> ⛔ **Do NOT add `content_hash` or `is_operator`** — both are live snake_case properties, and mapping them would create the defect this task removes:
> - `content_hash` is a real, indexed Point property and **an existing test asserts it is a legitimate filter key** (`tests/test_security.py:28-30`). Refusing it reddens that test and removes the filter the index exists for.
> - `is_operator` is a live Cypher property (`projection/entities.py:3123`: `n.is_operator=$isop`; `sdk.py:5200`: `MATCH (n:Point {is_operator: true})`) and **`isOperator` does not exist anywhere** (`grep -rn isOperator` → no output). Mapping it would send callers to a property that matches nothing — S3 relocated, not removed.
> ⛔ **Do NOT refuse every non-camelCase key** — `search_keys`, `span_start`, `source_turn_id` are snake_case and legitimate.
> ⛔ **Do NOT build the map from `projection/entities.py::_POINT_DECLARED_PROPS`** — it is a *replay-parity* declaration with mixed spellings (`entities.py:2612-2624`), not a wire-property authority.

**Step 4: run** `uv run python tools/test_lane.py run -- tests/test_security.py tests/test_15429_search_door_contract.py -v` → both PASS, `tests/test_security.py` still green.

## Task 4: MCP — `claim_class` on the ONE live door (S4 — MCP half)

**Files:** modify `tortoise/mcp_server.py:8112` (`tortoise_search_knowledge`); test as above

**GATE: Precondition 3 — Daniel's answer recorded first.**

**Step 1: write the failing tests at the HANDLER boundary** — not the SDK signature. `test_read_surface_is_a_param_not_a_new_tool` inspects SDK signatures and therefore cannot see this gap (carried from #9725).

```python
class Stub:                      # accepts POSITIONAL args: the handler calls search_knowledge(query, mode, …)
    def __init__(self): self.seen = {}
    def search_knowledge(self, *a, **k): self.seen.update(k); return [{"id": "p1", "claim_class": "derived"}]

def test_mcp_search_knowledge_forwards_and_shows_claim_class(monkeypatch):   # S4
    stub = Stub(); monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: stub)
    out = mcp_server.tortoise_search_knowledge(query="x", claim_class="derived")
    assert stub.seen["claim_class"] == "derived"
    # the list arm is wrapped by _row_section_envelope into a ToolResult (a pydantic
    # model, NOT a dict) — read structured_content, not out["result"]
    assert out.structured_content["result"][0]["claim_class"] == "derived"

def test_mcp_search_knowledge_declares_claim_class():        # the schema IS the signature
    assert "claim_class" in inspect.signature(mcp_server.tortoise_search_knowledge).parameters
```

> `_safe` invokes `search_knowledge` **positionally** (`mcp_server.py:8168`), so a stub taking only `**k` raises `TypeError` — which `_safe` swallows into a `_SafeError` (a dict), i.e. a silently wrong test. Hence `*a, **k`.
> And `_row_section_envelope` returns a **`ToolResult`** (a pydantic `BaseModel`) for a list result — `mcp_server.py:7941-7946` — so `out["result"]` raises `TypeError`. The in-repo idiom is `result.structured_content` (`tests/test_retired_tools.py:234`). Using a dict-returning stub to dodge this would bypass the envelope and grade nothing about the served wire row.

**Step 2: run** → FAIL (`grep -c claim_class tortoise/mcp_server.py` → **0** today).

**Step 3: implement.** Add `claim_class: str | None = None` to `tortoise_search_knowledge` and forward it into `search_knowledge`. Keep `_row_section_envelope` untouched — the row shape must not move. ⛔ **Do not touch the retired `tortoise_search` shim or its registry entry** (Precondition 2): its `use_instead` text already tells callers to use this door, and widening a retired name is a served-surface change with no caller.

**Step 4: run** → PASS. **Step 5:** `uv run python tools/surface-target-check.py` → still 27 / 40.

## Task 5: REST — `claim_class` on the two `GET /v1/search` routes (S4 — REST half)

**Files:** modify `tortoise/hosted_api.py:17546`, `tortoise/selfhost_api.py:366`, `:278-287` (`_point_out`), `:92-96` (`PointResponse`); route tests

**GATE: covered by the same answer as Task 4** (one decision, two surfaces).

**Step 1: write the failing tests** — each must prove the parameter reaches the accessor *and* that a row can be read back:

```python
def test_hosted_search_route_forwards_claim_class(client, monkeypatch):     # S4
    ...   # assert claim_class=derived reaches the search accessor
def test_selfhost_search_route_shows_claim_class_on_a_row(client):          # the annotation half
    ...   # assert the response body carries claim_class on at least one row
```

**Step 2: run** → FAIL (both routes take `q` and `limit` only).

**Step 3: implement, and take the decision rather than deferring it.**
- **Hosted** (`:17546`): add `claim_class: str | None = Query(None)`, forward it. Rows already pass through `props = dict(r)` with a `pointKind`→`kind` rename (`:17700-17707`), so the class rides out without a shape change.
- **Selfhost**: add the parameter **and** widen the response, because a filter the caller cannot observe is half a feature — and the point of epic #2349's indicator (3) is *observability*. Concretely: add `claim_class: str | None = None` to `PointResponse` (`:92-96`) and to `_point_out` (`:278-287`). ⚠️ **`_point_out` is fed three different row shapes** — raw node properties from the `/points` routes, registry REST models, and `SearchResult.to_dict()` from `/search` — and the marker lives under **`claimClass`** on a raw node (`claim_class.PROP`, `claim_class.py:148`) but under **`claim_class`** on the hybrid search row (`sdk.py:47895`, `:47938`). So read the fallback chain, exactly as the function already does for `pointKind`/`kind`/`point_kind`:
  ```python
  "claim_class": result.get("claim_class", result.get("claimClass")),
  ```
  Reading only the snake_case key serves `null` for every derived claim on three of the four routes — a wrong-empty on the very field the widening exists to make observable. Add one test case per route family so the chain is graded, not assumed.
  ⚠️ **Cost, stated plainly, and it is larger than "route-local":** `_point_out` is called by **three** routes (`POST /points` `:314`, `GET /points/{id}` `:363`, `GET /search` `:375`) — and `GET /points` (the list route, `:317`) does **not** use it: it builds `d = dict(r[0])` in its own loop. Two consequences:
  1. Since `GET /points` declares `response_model=list[PointResponse]`, widening `PointResponse` without touching that loop makes it **advertise `claim_class` and serve `null` for every derived Point** — the same wrong-empty, on the route a caller would use to browse classes in bulk. So Task 5 must **also** route `list_points` through `_point_out` (its rows are exactly `_point_out`'s "raw-property dicts" shape) or add the identical fallback to its loop.
  2. `PointResponse` is **also** the declared `response_model` of the **advertised** `rest_spec` cell `(POST, /v1/points)` for `tortoise_create_entity` (`tool_registry.py:1436-1438`), so this widening changes an *advertised* tool's response model — a stronger surface claim than "the two `/v1/search` routes". **Name that consequence in the ONE question to Daniel**, or the approval obtained is for a smaller change than the one made.
  3. Serve `"claim_class": null` when the caller did not opt in, and say so in the manifest row: `unchanged_when_off` then reads **not byte-identical** (the key is present and null), which is the honest value. If byte-identity is wanted instead, use `response_model_exclude_none=True` on those routes — choose one and record it. Note that **neither `surface_manifest.py check` nor `surface-guard.py` can see this**: the manifest keys on `served_from`/`served_attributes` (the handler's code object), never on a response model.
  The widening is **additive** (no consumer breaks) and it needs the same approval — that is why it is one decision, not two. Include **one test case per route family** (`POST /points`, `GET /points`, `GET /points/{id}`, `GET /search`) so the fallback chain is graded rather than assumed.
  - If the approval is refused for the widening, then **also drop the selfhost parameter** rather than shipping a filter that cannot be seen, and record the route as unsupported for `claim_class` with that reason. Do not ship the half.

**If Daniel refuses the served-surface question outright**, the lane has a terminal instruction — do not improvise:
  1. Land **Task 3** (the filter-key homonym rule) — it is internal, needs no approval, and it closes S3 for every caller including `full_text`.
  2. Land **Task 6 Step 4/Step 5-first-bullet** — correct the two falsified doc sentences and the retired-door manifest row. Those are true regardless of the decision.
  3. Do **not** land Task 2 alone (an SDK parameter no surface can reach *is* S4 again).
  4. Post on #15429: Acceptance 3 is **blocked on a decision**, with the question, both citations, and the evidence already gathered — then stop. Do not substitute a private-only spelling for a served surface, and do not close the issue.

## Task 6: the parity assertion, measured — plus doc truth and the re-cut

**Files:** `tests/test_15429_search_door_contract.py`; `tortoise/claim_class.py:97-112`; `config/surface-manifest.yml:446-452`

**Step 1: the forward assertion — a COVERAGE check, not a dispatcher engine.**

Earlier drafts tried to grade every parameter's disposition by execution (honoured / refused / applied-by-every-arm / dispatcher / positional). That engine needed a new branch per shape and **could not go green on correct code** — which is itself the finding. The property actually worth asserting is smaller:

> **#15432's guard refuses every argument an arm does not honour. So the only way an argument can be accepted-and-dropped is if the guard never enumerates it at all.** The converse does not hold — a parameter can be honoured by **every** arm while appearing in no arm's set — so alongside the ordinary guard names there are exactly **two** exemptions, and each has a reason. (A third shape — `filters` — is a guard name like any other once Task 2 folds its separate clause into the rows; it needs no exemption.)

```python
DISPATCHER = {"mode"}                 # chooses the arm; never reaches one
APPLIED_BY_EVERY_ARM = {"limit"}      # forwarded by EVERY arm, so SEARCH_ARM_ARGUMENTS
                                      # names it nowhere (that file's own docstring says so)

def test_every_served_parameter_is_covered_by_the_guard():
    guard = set(TortoiseSDK.SEARCH_GUARD_ARGUMENTS)      # a tuple of NAMES — see Task 2
    for surface, handler in SERVED_HANDLERS.items():
        for p in caller_params(handler):
            wire = WIRE.get((surface, p), p)
            if wire in DISPATCHER:
                continue
            assert wire in guard or wire in APPLIED_BY_EVERY_ARM, (
                f"{surface} advertises {p!r}, which the guard never enumerates — so no arm "
                f"can refuse it, and it is accepted-and-dropped")
```

- ⛔ **`limit` is the parameter that has broken every previous draft of this test.** It is declared on all four served surfaces and is applied by every arm, so it is in **no** `SEARCH_ARM_ARGUMENTS` entry. Do not "fix" a red by adding it to the guard tuple: `limit` is in no arm's set, so guard membership would make `search_knowledge(limit=…)` **refuse on every arm** — repairing the test by breaking the product. The exemption belongs in `APPLIED_BY_EVERY_ARM`, and the two sets are kept distinct because a dispatcher *chooses* an arm while an every-arm parameter is *forwarded to* it.
- `SERVED_HANDLERS` is a **declared dict**, stated here so the implementer invents nothing, and it **includes the SDK door**: `{"sdk.search_knowledge": TortoiseSDK.search_knowledge, "mcp.tortoise_search_knowledge": mcp_server.tortoise_search_knowledge, "hosted.search": hosted_api.search, "selfhost.search": selfhost_api.search}`. ⛔ Dropping the SDK entry to get green would delete coverage of the door's own arguments — a guard that stopped enumerating `tag` would then red nothing.
- `caller_params(handler)` = `inspect.signature(handler).parameters`, **minus** `self` (the SDK entry is an unbound class function, so it appears), **minus** dependency-injected parameters. ⚠️ The predicate is **`not isinstance(pl.default, (params.Depends, params.Security))`** — a `minus` that is written as `isinstance(...)` **keeps only** `org` and does the opposite of what it says. `hosted_api`'s `/v1/search` declares `org: dict = Depends(get_current_org_gated)`: not caller-visible, cannot be "served", and must not be added to the served set to silence a red.
- `WIRE` carries **only** genuine renames, and only where the served name differs from the arm's: `("hosted.search", "q") -> "query"`, `("selfhost.search", "q") -> "query"`. ⛔ Do **not** map `("mcp…", "mode") -> DISPATCHER`: `WIRE.get((surface, p), p)` already returns `"mode"`, which is in `DISPATCHER`; mapping a key onto the *set object* makes the membership test raise `TypeError: unhashable type: 'set'`. (The two routes differ in *how* they pass the query — hosted positionally, selfhost by keyword — which the coverage check deliberately does not care about.)
- **The honour-vs-refuse behaviour per arm is already proven** by #15432's `test_no_declared_argument_is_silently_dropped_on_any_arm` in `tests/test_15429_search_wire_shape.py`. Do not duplicate it; this test closes the complementary hole (a served name the guard enumerates nowhere).

**Step 2: the REVERSE assertion** — the half that catches what this issue's framing predicts ("any argument added to `_tortoise_fts_query` tomorrow is dropped by every served surface tomorrow, silently, with no test able to see it").

```python
ARMS = (TortoiseSDK.list_knowledge, TortoiseSDK._query_points_by_tag,
        TortoiseSDK._search_sessions, TortoiseSDK._suggest_entry_points,
        TortoiseSDK._issue_insight, TortoiseSDK._tortoise_fts_query)

def test_every_public_arm_param_is_served_or_declared_internal():
    assert set(INTERNAL_ONLY) == set(ARMS), "an arm with no entry is UNGRADED, not clean"
    for arm, internal in INTERNAL_ONLY.items():
        public = {p for p in inspect.signature(arm).parameters
                  if p != "self" and not p.startswith("_")}   # `self` is unbound here
        served = served_params_for(arm)                       # DERIVED, not typed — see below
        assert served.isdisjoint(internal), (
            f"{arm.__name__}: {served & internal} is both served and declared internal")
        assert public == served | internal, (
            f"{arm.__name__} grew a parameter no surface serves and no declaration covers")
```

- **Define `served_params_for(arm)` as DERIVED from Task 1's `RecordingSDK`** — the recorded **CALLEE** keyword names plus declared positional slots — **not** from the served handlers' signatures. The distinction is load-bearing: the hybrid arm forwards the served name `include_retracted` under the accessor name **`include_terminal`**, so a signature-derived `served` would contain `include_retracted` while `public` contains `include_terminal`, and `public == served | internal` would red on correct code.
- ⛔ **…but INTERSECT the recorded names with the callee's DECLARED, CALLER-VISIBLE parameters:** `served = {n for n in recorded_kwargs if n in inspect.signature(arm).parameters and not n.startswith("_")} | positional_slots`. Two arms make both halves of that clause load-bearing:
  - **`full_text`** forwards `**filters` into `list_knowledge`, so any filter key the harness drives (`status="active"`) is *recorded as a callee keyword* while being no declared parameter — verbatim, `served` would contain it and the assertion reds on a correctly-filtered read.
  - **`tag`** forwards a **private** keyword: `self._query_points_by_tag(tag, _record_reads=False)`. `_record_reads` **is** a declared parameter of that accessor, so the intersect alone keeps it — and `public` filters `_`-prefixed names out, so `public == served | internal` becomes unsatisfiable: listing `_record_reads` in `INTERNAL_ONLY` breaks the "public knobs only" rule, and omitting it leaves it in `served` alone. Hence `not n.startswith("_")` on **both** sides.
- ⛔ **`served.isdisjoint(internal)` is not decoration.** With `==` alone, a name placed in **both** sets makes the assertion unfalsifiable: deleting the forwarding (so `served` shrinks) leaves the union unchanged, and the test stays green while a served parameter vanished — the exact failure it is presented as catching. Without the disjointness assertion, the cheapest route to green after adding a parameter is to append it to `INTERNAL_ONLY`, and nothing measures that choice.
- ⚠️ **`INTERNAL_ONLY` is keyed by the accessor FUNCTION, not its name** (`inspect.signature(arm)` is called on the key). And it must have an entry for **every** arm in `ARMS` — the completeness assertion above is what stops five accessors from being silently ungraded, which a single-entry dict would do while looking green.
- ⚠️ **`INTERNAL_ONLY` holds PUBLIC knobs only.** The `_`-filter already removes the seven private parameters (`_elevated_timeout_ms`, `_residency_key`, `_record_reads`, `_valid_time_rerank`, `_rerank_candidates`, `_truncation_out`, `_state_question_out`), so listing them here makes the union contain names `public` cannot contain and the assertion reds on the first correct run.
- `INTERNAL_ONLY[TortoiseSDK._tortoise_fts_query]` starts as the ~20 unadvertised public tuning knobs (`structural_kind`, `structural_hops`, `graph_ranker`, `fusion_k`, `fusion_weights`, `pool_size`, `query_date`, `time_aware`, `recency_boost`, `recency_field`, `search_keys_prf`, `w4_enrich`, `keep_numeric`, `leg_trace`, `read_status_out`, `ended_scope`, `entity_key_expansion`, `exclude_status`, `exclude_turn_echo_session`, …). **Build it by measurement; do not type it from this list.**

**Step 3: prove the parity test can fail, in THREE directions.** (a) Add a parameter to a handler → the coverage test must red; revert. (b) Add a public parameter to `_tortoise_fts_query` → the reverse test must red; revert. (c) **Append a name to `SEARCH_GUARD_ARGUMENTS` without teaching the guard about it → a coverage test must red** — this is the direction that catches the false PASS described in Task 2 (constant drifting from the rows), and neither (a) nor (b) can see it. **A parity test that cannot fail on a deliberate break is decoration**, and a gate that can only be broken from one side is half a gate.

**Step 4: correct the docs.** `tortoise/claim_class.py:97-112` states two things false today: that `tortoise_fts_query` takes `claim_class` (that verb is archived at `archive/sdk-methods/12901-sdk-final/`) and that the parameter is "reachable from the SDK ONLY" (`inspect` → no public SDK method takes it). Replace both with the shipped state, naming the served surface that now carries it.

**Step 5: rewrite the manifest rows — TWO rows, not one.** The existing `claim_class` entry is anchored to `response: tortoise_search` (`:444-455`), and that anchor must keep telling the **truth about that door**: `tortoise_search` is retired and its 9 parameters still exclude `claim_class`, so it will still never emit the key. Editing that row to describe the new behaviour would attach an emitted-key claim to a door that never carries it.
  - **Keep** the `response: tortoise_search` row, corrected to say plainly that this retired door never emits the key (the fact is unchanged).
  - **Add** a separate `- response: tortoise_search_knowledge` / `field: claim_class` entry — and **qualify it by arm**: that door emits `claim_class` only on `mode="hybrid"` (the annotation in `_tortoise_fts_query`, `sdk.py:47895`); its `full_text`/`tag` rows are raw `properties(n)` and would carry the camelCase `claimClass`, not `claim_class`. A row with no arm qualifier would attach an emitted-key claim to three arms that never carry it — the same error this step's rationale rejects for the retired door. State which spelling each named door serves.
  Then prove you read the rows you touched: `grep -n "field: claim_class" config/surface-manifest.yml`, and confirm each `response:` anchor is a live or retired name `tools/surface_manifest.py` accepts.

**Step 6: full verification.**

```bash
uv run python tools/test_lane.py run -- tests/test_15429_search_door_contract.py tests/test_15429_search_wire_shape.py tests/test_11609_read_containers.py tests/test_11609_p12_query_destination.py tests/test_security.py -v
uv run python tools/surface-target-check.py                        # 27 / 40
uv run python tools/surface_manifest.py cut --commit <main sha>    # Tasks 4/5 moved served_attributes + served_from
uv run python tools/surface_manifest.py check                      # manifest agrees with the document
uv run python tools/surface-guard.py                               # no growth against the high-water pin
```

---

## Rejected alternatives (and why)

- **Build a second argument table / a second guard.** *Rejected:* #15432's `SEARCH_ARM_ARGUMENTS` + table-driven guard already covers all six arms. A second copy is the defect this issue names. This plan adds **one entry** to the existing table.
- **Derive every served schema from the SDK signature.** *Rejected:* `_tortoise_fts_query` has **37** parameters, **seven** private plus ~20 unadvertised tuning knobs. Introspection would publish them on the MCP wire — a far larger surface change than the one being approved — and cannot represent `**filters`, which the MCP wrapper refuses outright.
- **Widen the retired `tortoise_search` shim.** *Rejected:* it is excluded from the 27 live tools and its `get_tool` shim already says `RETIRED — use tortoise_search_knowledge(...)`, naming the mode and parameters. Widening a retired name is a served-surface change with no caller.
- **Route `tortoise_search` through `search_knowledge` so one code path serves both.** *Rejected:* it wraps the result in `_row_section_envelope` (`mcp_server.py:7889`), changing a served shape the plan was not asked to change — and the name is retired anyway.
- **Refuse every non-camelCase filter key.** *Rejected:* `search_keys`, `span_start`, `content_hash` and `is_operator` are snake_case and legitimate; it would break real callers and an existing test to fix one homonym.
- **Add a wire projection to the two `/v1/search` routes.** *Rejected as speculation:* they reach only the `hybrid` arm, whose rows are built dicts and carry no vector. `#15432` deliberately claims less than "no read leaks" for this reason. It is recorded on the issue as **latent** — `hosted_api.py:17700-17707` has no projection — and gets a fix when a vector actually reaches it.
- **Ship a selfhost `claim_class` filter without showing the class on the row.** *Rejected:* a filter whose effect the caller cannot observe is half a feature, and epic #2349 indicator (3) is about *observability*. Either widen the response (Task 5) or do not ship the parameter.
- **Merge #10621's bounded-read work in here.** *Rejected:* different axis, different decision, different measurement — and it would let a partial PR `Closes` a P0 it never touched. #10621 stays open, cross-linked.
- **(Withdrawn, recorded so it is not re-proposed) an OUT carve-out for `sessions` / `entry_points` / `issue_insight`.** A first draft exempted them on "no symptom measured". Measurement falsified that, and #15432's guard now covers all six arms — a carve-out resting on "not measured" does not survive being measured.

## Acceptance (mirrors the issue)

1. `claim_class` has one working spelling: the hybrid arm reaches `_tortoise_fts_query`'s pre-truncation filter and annotates every Point; `full_text` refuses rather than building `n.claim_class`. *(S3, S4)*
2. Every filter-key refusal carries a fixable third part (`#10183`), and genuine snake_case properties (`content_hash`, `is_operator`) still pass. *(S3)*
3. `claim_class` is reachable from at least one served surface, and `tortoise/claim_class.py` no longer claims a retired verb takes it or that it is SDK-only. *(S4)*
4. The parity assertion holds **in both directions**, measured by execution, with the accessor spelling declared. *(the durable product)*
5. `tools/surface-target-check.py` → 27 / 40; `surface_manifest.py check` green **after** the re-cut.
6. S1, S2 and S5 remain fixed — #15432's suites stay green; this plan must not regress them.

## Runtime prerequisites

- No new dependency. No migration. No new CI job — every proof rides an existing suite.
- Suites run through `uv run python tools/test_lane.py run`. A full `tests/` run needs a box that can carry it (~41k tests); a dead run proves nothing about `main` (`AGENTS.md` → Testing).
