# Contributing to Tortoise

Thanks for wanting to contribute. Tortoise is the epistemic graph engine from
Premise Labs — a small team. Before you open a PR, please read this page and
the license note below.

## What this project is

Tortoise is licensed under the **Business Source License 1.1** (BSL) — see
[LICENSE](LICENSE). BSL is **not** an OSI open-source license: you may read,
use (within the Additional Use Grant), and modify the code, but the license
terms differ from MIT/Apache/BSD. Four years after publication the project
converts to **MPL 2.0**.

This matters for contributions: because the project is BSL today (and MPL 2.0
later), we need a clear license grant from every outside contributor. See the
[contribution license note](#contribution-license-note) below.

## Ways to contribute

- **Bugs & feedback** — file a bug report via the [bug template](https://github.com/daniel-ospina/tortoise/issues/new?template=bug_report.yml), or ask/chat in [Discussions](https://github.com/daniel-ospina/tortoise/discussions).
- **Questions** — Discussions, not issues.
- **Code** — see below. Please open an issue or a Discussion first for anything
  non-trivial: this project is small and deliberately scoped, and we route
  inbound through a triage queue — a PR that arrives without a tracked issue
  may be closed and queued rather than reviewed in place.

## Opening a pull request

1. **Start from a tracked issue.** If your change isn't already an issue,
   open one first and reference it in the PR.
2. **Fork + branch.** Work on a descriptive branch; keep the change small and
   focused.
3. **Add the contribution license note.** Every PR must include the donation
   statement below (the PR template has a checkbox for it). PRs without it
   cannot be accepted.
4. **Tests.** Tortoise runs `uv run pytest tests/ -v` (Python 3.12+; Docker
   FalkorDB lane by default — see [AGENTS.md](AGENTS.md) for the embedded
   carve-out). Add/adjust tests for your change and make sure the suite passes
   locally.
5. **CI must be green.** The project's checks (lint, tests, drift gates) run
   on every PR.

## The MCP tool surface and public SDK methods cannot grow by accident

> ⛔ **THE RULE.** You may not add or remove a tool from the MCP surface, or a method from the
> SDK surface, without **human approval from Daniel**. This is a mandated rule, not a
> suggestion: the procedure below is the *mechanism*; Daniel's approval is the *authority*.
>
> **WHY IT EXISTS.** The surface is the contract every agent and every customer integration is
> built on. Changing it changes what every agent can see and do, so it materially affects
> customer outcomes — it is not an implementation detail.
>
> **WHAT TO DO.** Get Daniel's approval **first**, before you write the change or re-cut
> anything, through the repo `AGENTS.md` "USER QUESTIONS" / "DECISION RELAY" path: say which
> tool or method, what it does, and why it is needed. Then follow the steps below, which record
> that approval in `docs/product/canonical-mcp-tools.md`; a later `tools/surface_manifest.py cut`
> copies it into the manifest.
> A green gate is **not** the approval — see *What the gates do and
> do not prove* below.

Adding an entry to `TOOL_REGISTRY` in [`tortoise/tool_registry.py`](tortoise/tool_registry.py) does not
just register a tool — it **expands what every agent can see**. That surface grew to 98 MCP tools and
150 public SDK methods without anyone deciding it should, so it is now gated. (The #3863 curation then
retired 16 names; the live surface is 82 MCP tools, and the gate's baseline in
`config/surface-manifest.yml` records every one of them.)

The gate: **`tools/surface-guard.py`** (CI job `surface-guard`, part of the required `python-ci-gate`)
compares the live declaration against the frozen baseline in
[`config/surface-manifest.yml`](config/surface-manifest.yml) and **fails closed** on any added tool,
any added public SDK method, any removal, any **changed SDK binding** (which method a tool fronts), any
change to how a tool is served (HTTP vs stdio-only), a registry whose entry count no longer matches the
baseline (a duplicate name a name comparison cannot see), or an exemption that has become reachable. A
missing, unreadable, or malformed baseline is also a failure — including a **duplicate row name**, which
a name-keyed comparison silently drops and so cannot verify, and a row whose `name` is not a non-empty
string (which used to crash the check with a traceback rather than fail closed) — as is an unreadable
served-surface declaration: the guard must never skip a check and still report success. An SDK row is
identified by its name: it must be `sdk:<its method>`, so a row that renames a real method or fronts an
existing method under a new name is a failure rather than an invisible addition.

**What the gate does *not* fail on: an added field on an existing response.** A field that is off
by default, and leaves the response unchanged when it is off, is neither a new tool nor a new
endpoint — so it does not gate **as an addition**. The precedent is the W4 why-layer key: written
only when `TORTOISE_W4_ENRICHMENT` is truthy (1/true/yes/on; unset or `0` means off), with every
other field byte-identical when it is absent. It was recorded on the `tortoise_analyze` response,
which #11609 batch 1 archived — the live examples are `tortoise_search` and `volunteer_context`
(the latter's `why` key is a DIFFERENT one, present by default).

**One qualification: the gate also fingerprints implementations.** It records a digest of each
registered tool's own code object, so a field added *inside a tool's handler* changes **that tool's**
fingerprint (`served_from`, the code digest) and reds the gate, correctly, as a changed implementation
rather than a new tool. A new PARAMETER moves a second cell as well (`served_attributes`, which hashes
the handler's `__defaults__`/`__annotations__`) — re-stamp both to what `tools/surface_manifest.py
check` derives. ⚠️ Only the edited tool's row moves: the digest covers bytecode, names and constants
and deliberately EXCLUDES the source position, so a pure code move — and every tool defined after the
edited one — is unaffected. (A docstring edit DOES move it: a docstring is a `co_const`.) Add response
fields in the SDK or assembly layer, not inside a tool function.

**And it must still be recorded.** Every such addition goes in the `response_fields` block of
[`config/surface-manifest.yml`](config/surface-manifest.yml), rendered as a table in
[`docs/product/mcp-sdk-surface.md`](docs/product/mcp-sdk-surface.md). Two of `check`'s properties
defend that record: an empty or missing `response_fields` block is a failure, and every entry must
name a tool or endpoint that exists in the manifest — so the record can be neither deleted nor left
unanchored.

**Be precise about the half the machine cannot check.** Nothing inspects response bodies at
runtime, so a field that nobody recorded at all is **not** caught by any check. That half is a
reviewing obligation, and it is stated as one rather than implied to be automatic. The carve-out is
about what the guard *fails* on — not about what goes *unrecorded*. An unrecorded field has no
approval behind it and the carve-out does not cover it.

The baseline cannot be *edited* either. `tools/surface_manifest.py check` (the same required job) also
**re-derives the whole baseline from the declaration** and reds on any difference outside the columns that
are not a function of the code. Those columns are exactly `NON_DERIVABLE_ROW_KEYS` and
`NON_DERIVABLE_DOC_KEYS` in the tool (the authority — read them there): `used_by`, `recommendation`,
`basis` and `reason` (they read a machine-local call log), the human `approval` reference and `exemption`
flag, and the doc-level `cut_at_commit` / `high_water_counts` / `response_fields`. The top-level
`approval_status` / `approval_principal` / `approval_pr` / `approval_date` are **read from**
`docs/product/canonical-mcp-tools.md` by `tools/surface_manifest.py::read_approval` at cut time and **are
compared** by `check` — a hand-edit that disagrees with the document reds the lint (#4185; the flip
landed in #8144). `tools/surface-guard.py` independently re-reads the same document and reds a manifest
that **claims** an approval disagreeing with it. One
consequence worth stating plainly: the remaining columns **are** editable in a PR, so the review evidence a reader
sees in the generated document is not gate-verified — the served surface is. So hand-editing the
baseline's `counts:`, a row's description, its `class`, `served` or `served_from`, or any other derived
cell is a red build, not a shortcut: change the registry, then re-cut.

Two things a re-cut does not carry forward, and that are updated by hand: the per-row
`approval` audit reference (a re-cut resets it to `null` and refuses to do so silently, #4598 —
restoring one is OPTIONAL and nothing validates it; the approval itself now lives in the canonical
doc, not on the row), and `baseline_counts` in
[`config/surface-order.yml`](config/surface-order.yml), the frozen keyword distribution the derived
`counts:` is checked against. The check reads that table for `keywords`, `tokens`, `family_rank` **and**
`baseline_counts`, and refuses a table whose shapes or ranks are wrong or whose `baseline_counts` is
empty — an empty table cannot turn the distribution check off. If an added tool moves the distribution,
the check reds until the order table records the new expectation. Note what the approval reference does
and does not do: **nothing machine-validates it.** The approval itself lives in
`docs/product/canonical-mcp-tools.md`, which a later `tools/surface_manifest.py cut`
copies into the manifest (#4185); the per-row `approval` is an
audit reference, not a gate. The carrier for the approval is the **#4282 mandate above and Daniel's
review** — not a
machine control. (The repository ruleset the #3863 scope doc proposed as that carrier was **rejected by
the owner on #4282** as over-engineering; do not re-introduce one.)

**"Added tool" means the advertised surface, not just the registry.** A tool can reach agents without
ever entering `TOOL_REGISTRY`, by three routes the guard checks separately, because each is invisible
to the others:

1. **Registered on the server** — a `@mcp.tool()`-decorated function in `tortoise/mcp_server.py`, or a
   direct `mcp.add_tool(...)`. Caught by enumerating the served set through **both** the pre-transform
   aggregate and the protocol `tools/list` path and reding on anything undeclared in **either**; each
   view alone has a blind spot, since the pre-transform view misses transforms and the protocol view
   applies auth/visibility filtering.
2. **Injected by a server-level transform** (`mcp.add_transform`, whose `list_tools` appends a tool —
   `mcp_server.py` already uses that API for `_HTTPToolFilter`). Caught by the **`allowed_transforms`**
   check, which is derived from the `add_transform` call sites in `mcp_server.py` and reds on any
   transform beyond the frozen set.
3. **Replacing a frozen-baseline tool's implementation** — `mcp.add_tool(fn)` where `fn` reuses a
   frozen-baseline name silently REPLACES it while leaving the name set and the entry count identical. Caught by the
   per-row **`served_from`** fingerprint, which records the **code object** behind each tool
   (`co_filename:sha256` over the code object's bytecode, names and constants) — deliberately not
   `__module__`/`__qualname__`, which are writable strings a shadow implementation can simply copy
   from the tool it replaces. `co_firstlineno` is deliberately **not** part of the identity: a pure
   code move is not a change to the served implementation.
4. **Changing a served tool's DECLARATION** — a parameter default or an annotation is not in the
   code object (it hangs off the function, built by the `def` statement), and the MCP `inputSchema`
   publishes it, so `served_from` cannot see `def tortoise_search(q, limit=10)` becoming `limit=99`
   (#4192). Caught by the per-row **`served_attributes`** fingerprint, which hashes `__defaults__`,
   `__kwdefaults__` and `__annotations__` in order. It is a **separate cell, not part of
   `served_from`**, for one measured reason: `tools/surface-guard.py` is **pinned to the base ref**
   in CI (#5132/#4606), so the copy that measures a PR cannot know an input added to it — folding
   the attributes in re-stamps all 82 rows and the pinned guard then reds on every one of them,
   making the required check unsatisfiable by any PR. A separate cell leaves `served_from`
   byte-identical, so the pin keeps enforcing the implementation half, while the declaration half is
   enforced by `tools/surface_manifest.py check` on a PR and by the guard on the tree itself.

**Scope, stated plainly.** The gate constrains the *registration routes* — what `TOOL_REGISTRY`
declares, what the server registers, and what the transforms do. It is **not** a security boundary
against someone who edits `mcp_server.py` and `tools/surface-guard.py` together; a party who can edit
the guard can defeat any gate, and the control for that class is Daniel's review — the #4282 mandate
— not this check. What the gate guarantees is that the surface cannot grow as a **side effect** —
silently, in a diff nobody reads, through a route nobody chose.

**What the gates do and do not prove.** `tools/surface-guard.py` and
`tools/surface_manifest.py check` are **drift / consistency controls**. They compare the live
declaration against the frozen baseline, so they catch a change that is *unrecorded* — a new tool or
method that entered the code without the baseline being re-cut. They **cannot** prove that Daniel
approved an expansion: a change that updates the registry **and** the baseline together satisfies
every property and passes both. The approval is carried by the mandated rule above and by Daniel's
review, never by a machine check. A lane that reads a green gate as "approved" will not seek
approval — which is the one failure this section exists to prevent.

**The two identity cells are measured by two copies of the tooling on a PR.** `served_from` is
checked by the guard **pinned to the base ref** (that pin is what stops a PR stubbing the gate in
its own commit), and `served_attributes` by `check`, which is deliberately **not** pinned because a
pinned generator can never be fixed (#5192). Both run in the same required job, so a changed default
or annotation still reds CI; what differs is only which copy measures it — a PR that also rewrote
`tools/surface_manifest.py` could defeat the second half in the same commit, exactly as it could
defeat the twelve `check` properties. The implementation half keeps the stronger guarantee.

**They also compare the declaration to a *snapshot*, not to the owner's *target*.** The baseline in
`config/surface-manifest.yml` is frozen from the implementation, so a surface that is roughly 3x over
the owner-approved target recorded in
[`docs/product/canonical-mcp-tools.md`](docs/product/canonical-mcp-tools.md) and
[`docs/product/beta-sdk-surface.md`](docs/product/beta-sdk-surface.md) still passes every gate —
which is exactly how the owner came to be asked for the same approval five times (#4185).
**`tools/surface-target-check.py`** closes that gap: it reads the target out of those two docs and
reds when the live surface differs, printing the numbers and the deltas. The target is never a
constant in code; if the docs stop carrying an unambiguous number the tool refuses. It is
deliberately **not** in the required CI gate while the gap is genuinely open (a permanently-red
required check would block unrelated merges), so run it directly:

```bash
uv run python tools/surface-target-check.py
```

**CI's `surface-guard` pins the BASE copy of `tools/surface-guard.py`**: it copies `origin/main`'s
guard over the PR's and runs it against the PR tree, so a change to what the guard *enforces*
cannot be green in its own PR. #4185 was therefore split into **two PRs** — the tooling
(`read_approval`, `tools/surface-target-check.py`, the scoped provenance comparison) landed in
[#8026](https://github.com/daniel-ospina/tortoise/pull/8026), and the flip
([#8144](https://github.com/daniel-ospina/tortoise/issues/8144)) removed the four `approval_*` keys
from `NON_DERIVABLE_DOC_KEYS` and flipped the committed copy to the derived `approved` once the
post-#8026 guard was on `main`. The base-pinned guard no longer demands per-row approvals, so the
flip is green.

Do not "resolve" a red by stamping every row with the doc's approval: that would record per-row
owner approvals nobody gave, and the per-row field is an audit reference, not the gate.

**To propose an addition**, in the same PR:

1. Change the registry.
2. `uv run python tools/surface_manifest.py cut` — folds the change into the baseline. The baseline's
top-level `approval_status` / `approval_principal` / `approval_pr` / `approval_date` are **read from**
`docs/product/canonical-mcp-tools.md` (#4185) **at cut time** — the cut copies whatever the doc
records right then. A re-cut resets the per-row `approval:` audit reference to `null`; it **refuses**
(#4598) rather than blank a recorded one silently, so pass `--allow-approval-reset` to accept that drop
deliberately (those references are optional audit records and nothing machine-validates them).

   A re-cut **carries the observed-usage evidence forward** — `used_by` / `recommendation` /
`basis` / `reason`, and a recorded `exemption: true` — instead of re-deriving it from
`~/.tortoise/analytics_fallback.jsonl`, which is the cutting box's own call log and not a
function of the code (#10914). So the census the owner reads does not move on a routine
re-cut: it is **frozen evidence**, and a new row is recorded `never called` rather than
stamped with whatever the lane happened to call. `--refresh-observations` is the one
deliberate way to re-stamp those columns from this machine's log — use it when you mean to
move the census, and it lands in a reviewed diff like any other edit.

3. `uv run python tools/surface_manifest.py render` — regenerates
   [`docs/product/mcp-sdk-surface.md`](docs/product/mcp-sdk-surface.md).
4. Get the owner's approval and record it in the canonical doc: `approval_status: approved`,
   `approvedBy`, `approved`, and `approval_pr`. **Then re-run `cut` (step 2).** The manifest is a
   committed snapshot, so the doc's approval reaches it only when a `cut` copies it: recording the
   approval *after* the cut leaves the committed copy stale, and a re-cut is what carries it
   forward. `tools/surface_manifest.py check` is what catches the stale copy — it compares the four
   `approval_*` keys against `read_approval`'s derivation (#4185; armed in #8144) — and
   `tools/surface-guard.py` reds a manifest that claims an approval the doc does not record. A per-row
   `approval:` remains an optional audit reference (nothing machine-validates its format); it is
   no longer the approval gate. The `exemption: true` flag is **not** an approval
   carve-out — it records a method deliberately outside
   the reachable set, and the guard reds if such a method later becomes reachable.

**To REMOVE a symbol** (a tool from `TOOL_REGISTRY`, a public method from `TortoiseSDK` — a
`RETIRED_USE_INSTEAD` forward is **graded** by this gate but is not a removal source, see the
end of this paragraph), the cut **refuses** a symbol that disappears with no record —
whenever a committed baseline exists to compare against (a first cut is not gated; deleting
`config/surface-manifest.yml` first, or splicing one row out of the baseline by hand, defeats the
comparison — no gate can see a removal both documents already agree on, so take the archive
route and do not hand-splice a removal — #12327 tracks the pin that would see it) — and both
halves of the baseline are compared (`rows:` and `retired:`, because a retired MCP name is
still served), unless the committed baseline carries no `retired:` half, which `check`
already reds — the cut then says that half was not compared
([#12237](https://github.com/daniel-ospina/tortoise/issues/12237)): account for it by an
`archive/MANIFEST.json` entry of the matching kind (`tools/archive_surface.py
archive mcp-tool|sdk-method <symbol> --batch <slug> --reason <text>`, run **before** the
deletion — see [`archive/README.md`](archive/README.md)). For an **SDK method** that entry is
ONE HALF of the record: it must be paired with `RETIRED_SDK_METHODS` / `REMOVED_SDK_METHODS`
(the SDK's fail-closed `AttributeError` record). **The two halves are ONE record and BOTH are
required** — the freeze keeps the code, the map records the departure, and neither alone is the
record: a map entry with no frozen code deletes a method that no other gate compares against
the archive (`archive_surface.py check` iterates the archive manifest, so an unfrozen method is
invisible to it), and a frozen method with no map entry leaves a caller with a bare
`AttributeError` (which `check` reds from its own side). The ONE exception is a **stated
rename**, which keeps no code by design: its record is the map entry plus
`--allow-removal <symbol> --allow-removal-reason <why>`. A
`RETIRED_USE_INSTEAD` entry is **not** a route for a removal, and the refusal no longer pretends
it is: with the declaration still live the symbol is RETIRED rather than removed (it is still
served, and the baseline's `retired:` half is compared), and with the declaration gone the map
key dangles, which the cut refuses as a contradiction. So do not archive a forward entry: while
its KEY is in the map, `archive_surface.py archive` refuses it ("a `RETIRED_USE_INSTEAD`
forward entry — still SERVED"); with the key and the declaration BOTH gone it refuses too
("has no `ToolDefinition` … nothing to archive"); and `archive/README.md` says the same of the
23 committed entries. To really remove such a tool, delete the map KEY first (it is then an
ordinary `TOOL_REGISTRY` tool, and neither half of the baseline loses a name), archive it, then
delete the declaration. A genuine **rename**
passes `--allow-removal <symbol> --allow-removal-reason <why>`, which is logged in the cut output and belongs in the PR
body — and for an SDK method that is also the route out of the map-only shape: the recorded rename
procedure (old name into `RETIRED_SDK_METHODS`, method gone from `sdk.py`) is exactly a departure
with no freeze, so a stated rename accounts it, while an unstated one is refused with "FREEZE IT
FIRST". The refusal runs **before** the write, so a refused cut leaves the baseline intact —
the committed baseline is the only list of what USED to be there.

**A red `surface-guard` is the gate working, not a bug.** Do not resolve it by editing the baseline to
match the registry — that is precisely the unapproved expansion the check exists to catch. The curated
list, including what each tool does, what uses it, and the recommendation for it, lives in
[`docs/product/mcp-sdk-surface.md`](docs/product/mcp-sdk-surface.md).

## A finding must carry the tree it was measured against

A defect report is **true of the tree it was measured on** and may be **false of the product**. Three
lanes once reported a defect that was already fixed on `origin/main` — each measured against a stale
worktree or an un-rebased branch. One follow-up was about to be closed as *moot* for a file that
exists on main; one epic phase was sequenced as *blocking* to re-implement a defect that commit
`65b26f6c2` had already fixed (#4290). Worktrees do not self-update, so a six-day-old checkout reads
exactly like a live defect unless the report says which tree it came from.

Every finding therefore carries **one machine-produced line**:

```text
Measured at: <ref-label>@<40-hex-sha> on <YYYY-MM-DD>
```

Do not hand-type the SHA. Run the emitter in the checkout you actually measured against and paste its
output into the issue or comment:

```bash
uv run python tools/finding_provenance.py --emit
```

Before reporting, ask the cheap question — *is my checkout behind, and by how many commits?*:

```bash
uv run python tools/finding_provenance.py --checkout
```

The gate is mechanical, not a convention. [`tools/finding_provenance.py`](tools/finding_provenance.py)
answers whether the finding was measured against a tree that **contains** the fix — using an ancestry
test (`git merge-base --is-ancestor`), never SHA equality — and **fails** on a stale measurement:

```bash
uv run python tools/finding_provenance.py --validate finding.md            # contains current origin/main?
uv run python tools/finding_provenance.py --validate finding.md --fix 65b26f6c2   # contains the claimed fix?
gh issue view 4009 --json body -q .body | uv run python tools/finding_provenance.py --validate -
```

Exit `0` = current, `1` = stale / undated / predates the fix, `2` = environment error. **A missing
`Measured at:` line is a failure, never a pass** — a free-text field nothing validates is the defect
the gate exists to remove. The `.github/workflows/finding-provenance.yml` job runs the same check when a
finding issue is opened (and on demand via `workflow_dispatch`), annotating an undated or stale finding
with the `provenance-stale` label instead of letting it be acted on silently. It exempts
`beta-feedback` reports — an external report is about a released version, not a commit.

## A test asserts behaviour; a document states the target

> ⛔ **THE RULE.** A test's subject is what the code DOES — an output, a refusal, a durable
> state — never the text of a document. A document may state a target the code has not
> reached yet; that is the document doing its job, not a missing pin.
>
> **WHY IT EXISTS.** A test that asserts *the document matches the code as it is today* is
> circular. The document may not state a target the code has not reached, and the code is
> never judged against the design, so neither side can move first and the pair freezes in
> whatever state it happened to be in. The result is an inversion: **improving the code
> towards the design reddens the suite.** A mechanism that has to be defended against the
> product is not a guard rail.
>
> **THE LOOP, IN ORDER.** canonical document → behaviour test → code change. Never
> document → pin the current code → freeze both.
>
> **WHAT TO DO.** Before adding a test that reads a file under `docs/`, ask which of the
> two classes it is:
>
> - **invariant-protecting** — holds regardless of implementation: a cited symbol still
>   exists (`tests/_cite_resolution.py`'s real job), a document's frontmatter contract
>   validates, a design's own table stays internally consistent. **Keep it**, and say in
>   the test's own docstring which invariant it protects and why it survives a code change,
>   so the next reader does not have to re-litigate the decision.
> - **state-locking** — asserts that the document matches today's code or today's plan
>   text. **Convert it.** Assert the behaviour the document describes: build the state,
>   call the code, and check the output. If the behaviour is already asserted elsewhere,
>   delete the pin and leave a comment in that test naming the document it now carries —
>   never delete the pin when nothing asserts the behaviour, because an unasserted
>   behaviour is a regression, not a cleanup.
>
> ⛔ **AND A THIRD CLASS IS NOW DELETED RATHER THAN KEPT: the ADDRESS pin** (`#14924`). A
> test whose subject is a *citation* — a `file:line` number inside a document, a markdown
> table's counts, a document's own line cap, or a document's list of test NAMES — reds when
> prose moves and never when the product misbehaves. A stale address is a documentation
> defect: it is fixed in the document, not policed by the suite. `#14924` removed that class
> (`test_12184_shifted_cites.py`, `test_10000_cache_projection_cite_pin.py`,
> `test_13098_cypher_inventory.py`'s ~25-count pins and its §0/§1 prose arms,
> `test_memory_md_hygiene.py`'s line cap, and the report/evidence/plan-consistency pins),
> and where such a check has value it lives in the TOOL that measures it
> (`tools/cypher_inventory.py` as an on-demand tool; the `--check` count-pin CI step in
> `cypher-diff.yml` was itself retired by `#16609` as artifact measurement) rather than in
> a test.
> **OVERRIDES:** the `invariant-protecting` carve-out above, on TWO of its three examples.
> (1) *"a cited symbol still exists"* — the owner's rule for `#14924` is that a citation is
> not behaviour, so the symbol-resolution arms **in the files this change deletes** went with the
> address arms. ⛔ This does NOT retire the class: `tests/_cite_resolution.py` is KEPT — this PR
> changes only its own explanatory prose, never its resolver — so an address pin that a
> customer-facing artefact needs is still legal, and the resolver is still there to gate it.
> What changed is that the module now has **no caller**: its only two importers were the
> `tests/test_7949_capstone_measure.py` and `tests/test_7949_capstone_verdict_check.py` arms
> this PR deleted, so nothing is currently checked through it. ⚠️ STATUS 2026-12-06 (recorded, not a ruling): the
> `main`-red fix DELETED four of the address pins in those two files — the four that were red
> (`test_the_bundles_cites_resolve_where_the_bundle_says_they_do`,
> `test_the_readmes_line_citations_resolve_to_the_symbols_they_name`,
> `test_the_probes_line_citations_resolve_too`, and
> `test_a_stale_cite_in_the_readme_or_probe_names_the_resolved_line`), each red because a number
> in a document had drifted from the tree. ⛔ THIS NOTE DOES NOT CLAIM THE CLASS IS GONE FROM
> THOSE FILES: they still carry address pins (e.g.
> `test_7949_capstone_measure.py::test_the_probes_cross_file_cites_resolve_to_the_symbols_they_name`,
> `::test_the_per_surface_prose_cites_are_the_probe_tables_own_numbers`, and
> `test_7949_capstone_verdict_check.py::test_the_epic_scopes_verdict_gate_cites_resolve_where_they_say`),
> each of which re-reds `main` on the next insertion above its cite. Deleting those is the same
> action and the same rule; it was not done here because they were GREEN at this head and this
> lane's scope was the red set. ⚠️ STATUS (#15731, 2026-12): those files were then DELETED
> outright — the whole `#7949`/`#9075` document-pin suite — under the `#14948` ruling, so the
> surviving address pins named here went with their hosts rather than being re-pinned. The
> carve-out's PERMISSION is unchanged (an address pin a
> customer-facing artefact needs is still legal and still gated) and `tests/_cite_resolution.py` is
> still KEPT; what changed is that it currently has NO caller. Whether the repo keeps a
> consumer-less resolver, and whether the surviving address pins go, are the owner's calls,
> recorded here rather than taken. (2) *"a design's own
> table stays internally consistent"* — a document's own arithmetic is not behaviour either, so
> a pin that recomputes a report's stated totals from its own rows was NOT kept: it reds when the
> prose moves and never when the product misbehaves. ⛔ The carve-out's remaining example — *"a
> document's frontmatter contract validates"* — is UNTOUCHED and still on the keep side
> (`tests/test_doc_affiliation_frontmatter.py`), because frontmatter does not move on a rebase and
> a fail-open validator there is genuinely a product hazard. Evidence and the per-file
> classification: `#14924`'s PR body.
>
> **A RED IS A TO-DO, NOT AN ARGUMENT.** When a behaviour test cannot pass without a code
> change, file the code change with the failing test as its evidence. Do not soften the
> assertion to keep the old pin green, and do not edit the document to match the current
> behaviour — that reproduces the circularity in the opposite direction.
>
> **MUTATION EVIDENCE.** A behaviour test is worth its run only if some reachable change to
> the code makes it fail. State that change in the test (the repo's `(1) what value makes
> this test fail? / (2) does the test reach it?` doctrine), and for a conversion say which
> named test now carries the behaviour — the design decisions and this file's own citations
> are the record.

The MCP-surface rule above and this one are the same shape: a rule about *what the code
is allowed to claim*, enforced by a mechanism that cannot be talked around by editing the
prose next to it. See issue #13439 for the census that retired the first batch of
doc↔code pins.

## May this be committed to a public repo?

> ⛔ **THE RULE.** **This repository is public.** Before a file, a fixture, a docstring, an
> evidence bundle or a commit message is committed, answer one question about the *content*:
> **would we be content for a competitor, a customer and a counterparty to read it?** If the
> answer is not an unhesitating yes, the content belongs in the private company repo
> (`premise-labs`) and not here. `"it is only a draft"`, `"it is only a test fixture"`,
> `"it is not linked from anywhere"` and `"it is already on the internet"` are not answers.
>
> **WHY IT EXISTS.** A public repository is a publication, not a working directory. Every file
> in it — including the ones nobody writes a test for and the ones that get deleted later — is
> readable, fetchable and **still readable from the git history after the deletion**, so the
> mistake cannot be undone by a later commit that removes it. The failure is not dramatic: it
> is a draft whose cost arithmetic sat next to the price it justifies, where it reads as
> product documentation because that is where product documentation lives. It compounds
> because the same figure gets **restated** — in a test that pins it, in an E2E fixture that
> mirrors the artifact, in a docstring that explains it, in an evidence bundle that priced a
> measurement with it — and each restatement is a second publication that the deletion does
> not reach. That is what happened here (`tortoise#15536`): a counterparty agreement draft and
> our storage cost basis were in this repo, and the basis had been restated in a fixture, two
> test modules, a tool and three documents. ⚠️ **That list is what the removal reached, not a
> full audit** — several pre-existing sites still carry the same figures, measured and filed as
> `#15605`. Read it as "the restatement habit is real and it spreads", not as "every site was found".
>
> **WHAT TO DO.** Sort the content, then act. This is a test about the *audience*, not about
> which directory the file is in.
>
> | Class | Examples — what puts a thing in this bucket | Where it goes |
> |---|---|---|
> | **Third-party or commercial terms** | a contract, an NDA, a draft of one, an equity grant, licence terms, a revenue-share split, the arbitration body or governing-law forum, a definition of an "excluded field" | private — **even unsigned, even unsent**; the counterparty's terms are theirs to disclose |
> | **Counterparty identity** | who we are negotiating with, what stage it is at, the diligence list | private |
> | **Cost basis and margins** | what a unit of the service costs us, the multiple we sell it at, the comparables we anchored a price to, and where that leaves us relative to the market | private |
> | **Negotiation drafts and positions** | offer terms, walk-away numbers, a draft we have not sent, the reasoning behind a concession | private |
> | **Customer data** | an export, a transcript, a name, an address, a token — anything that identifies a customer and did not come with consent to publish | private, regardless of how small |
> | **Internal pricing math** | a budget rule ("a tier's cost ceiling is 30% of its price"), per-tier COGS, a margin floor, a launch go/no-go gate, a break-even or runway figure | private |
> | **Competitor-sensitive business strategy** | which segment we target, a planned price move, fundraise or cash position, a board or investor deck | private |
> | **The published offer — keep** | the price a customer pays, the allowance, the limit, the label, the unit, the overage rate | **here** — this is the product's contract, and the website, the SDK and the tests read it |
> | **How the product behaves — keep** | what a meter measures, what is refused and when, a latency SLO, an error's meaning, a dedupe rule | **here** |
> | **A measurement of the product's own behaviour — keep** | bytes per row, milliseconds per write, index size, row count, a coverage ratio | **here** |
>
> The line between the last three rows and the first row is the one that gets crossed by
> accident, because they sit in the same file: **`product/pricing.json` publishes what a
> customer pays and must not carry what we pay.** The cost basis, the margin multiple and the
> comparables anchor live in `premise-labs`, `finance-accounting/model/pricing-cost-basis.md`,
> and a deliberate pointer in the artifact says so.
>
> ⛔ **THE SPLIT INSIDE A FIGURE (`#15605`, owner-decided).** Not every number in the cost row is
> ours. **A rate printed on a vendor's own public rate card may stay** — Postgres storage's
> `$0.125/GB-month`, Neo4j's provisioned-GB list price, a comparable's published list price. Anyone
> can look those up, so publishing them discloses no thinking of ours. **A figure we derived or
> aggregated from them goes** — the provisioned-versus-hot conversion, the margin multiple, the
> "we are ~N % below market" conclusion, a per-GB cost of the service's own data. The test is one
> question: **could a competitor derive our margin from the number?** Yes → it is ours, and it is
> private. It is the vendor's own card line → it stays.
>
> ⚠️ **Refines, does not replace, the row above.** A vendor rate quoted *as our cost basis, beside
> our price* is still the disclosure — quote the card line (`$350 / 8 GB / month`), not the per-GB
> quotient we take from it. The quotient is our normalisation, and the quotient carried through
> an occupancy rule is our basis. When a public document needs the *argument* that rested on the
> removed arithmetic, rewrite it to name the **mechanism** and point at the private doc; do not
> quote the arithmetic and do not delete the argument.
>
> ⚠️ **A DIMENSIONLESS MULTIPLE IS JUDGED BY WHAT READS IT (`#15605` refinement, and the fix for a
> rule that did not reproduce its own table).** The question above is about dollars, and a multiple
> is not the same disclosure: a ratio of two public rates that **a published argument is computed
> at** stays, because withholding it deletes the argument rather than the number.
> `STORAGE-ARCHITECTURE.md` §17.4.4–§17.4.5 is stated at `584×` (`$73 ÷ $0.125`) and `778.7×` (the
> same ratio carried through the recorded 75 % occupancy) — those are that closed form's `ratio`, and
> both remain; §17.4.6 **re-bases the same closed form** on the measured dollar ratio (`C ÷ D` = `609`,
> not `778.7`) and says there why the rate ratio was the wrong basis, so a reader this rule sends to
> §17.4.6 must not expect `778.7` in it. **Kept means kept as the method's operand, not a claim of secrecy:** `778.7×` inverts
> in one multiplication to a per-GB conversion this rule withholds, §17.4.5 prints the derivation
> rather than hiding it, and **that per-GB conversion's dollars** stay out — §17.4.5 then goes on to
> print §17.4.3's *per-tenant* dollar lines, which are the residual `#15627` §5 measured and did not
> sweep and `#15605` now records (see the comment there), so do not read this paragraph as a claim
> that the section carries no dollars. Conversely a multiple that carries nothing but the removed
> cost claim goes with the claim — a “we cost N× the bill” line, or one **built on** a normalisation
> this rule withholds (the PRO per-GB form §17.4.1 prints only as its own expression, `$350 ÷ 8`,
> which is not the card's line). `778.7×` is not that case: its operands are `$73`, `75 %` and
> `$0.125`, all published, and the withheld figure is its *result* — which is the disclosed cost of
> keeping it, not a reason to keep a multiple whose own operand is already withheld.
>
> ⛔ **A FIGURE RESTATED IS A FIGURE PUBLISHED.** Before adding a number that came from the
> private repo, ask where that number is about to appear — the test that pins it, the fixture
> that mirrors the artifact, the docstring that explains the derivation, the evidence bundle
> that priced a run with it. Each of those is a publication, and moving the original later
> will leave them behind. If a *behaviour* needs the figure, assert the behaviour, not the
> value.
>
> ⛔ **AND IF THE CODE NEEDS THE FIGURE AT RUNTIME, IT IS AN INPUT — NOT A DEFAULT.** Take it
> as an explicit argument or an environment variable and **refuse** when it is absent
> (`tools/record_vector_write_cost_11691.py --cost-basis-usd-per-gb-month`, and
> `TORTOISE_COST_BASIS_USD_PER_GB_MONTH`). A default value is how the number gets re-typed into
> the repo it was just removed from, and a published artifact is not a private input — reading
> it back is the same disclosure with an extra step.
>
> **THE GATE IS THE QUESTION, AND THAT IS DELIBERATE.** The **figure classification** above is
> not machine-enforced, and adding a scanner for *it* would be the wrong fix: a regex can find a
> dollar figure and cannot tell a published overage rate from a cost basis, so it would either
> pass the next real leak or block honest work until someone added an allow-list. What makes the
> rule findable instead is that
> the places the **artifact and its loader** are re-entered now carry a pointer — the artifact's
> `billing.storage._internal_basis`, `tortoise/pricing.storage_dimensions()`'s docstring, and
> the private repo's own README. Keep those pointers when you touch those files.
> ⚠️ **Those three are not an exhaustive list, and this section does not claim to be one:** several
> pre-existing sites still publish these figures (see `#15605`, which measures them). A pointer is
> a signpost where the figure is *re-added*; it is not a certificate that the repo is clean.
>
> ⛔ **THREE OF THE MISTAKES IN THIS SECTION *ARE* MACHINE-ENFORCED (`#15919`), AND IT DOES NOT
> CONTRADICT THE PARAGRAPH ABOVE — READ THE SPLIT.** `tools/public_repo_hygiene.py` refuses a file
> on the two things a regex genuinely can decide: a private-only **location** (`product/strategy/**`,
> `product/competition/**`, `docs/{strategy,gtm,sales,finance,investors,legal}/**`, `*cost-basis*`,
> `*unit-economics*` — the directory *is* the disclosure; `PRIVATE_PATH_RULES` in the tool is the
> complete list) and a document that **says of itself** that it is private (`audience: private`,
> `confidential: true`, `type: strategy|gtm|competition|commercial`). A local-only `--semantic` pass
> asks a model whether a new markdown file reads as private strategy/commercial material; it **fails
> open** and never runs in CI. None of that touches the judgement above — whether a *figure* is a
> published rate or our cost basis is still a human call, and the tool says so in its own docstring.
> Two deliberate overrides: `audience: public` in YAML frontmatter, or `# public-repo-ok: <reason>`
> among the first 20 lines. Both lose to an explicit `audience: private` / `confidential: true`.
> Run it **before the commit** with `uv run python tools/public_repo_hygiene.py --staged`, and
> **before the push** with `uv run python tools/public_repo_hygiene.py --diff origin/main` — the two
> modes answer different questions, and only `--diff` sees a document added and then deleted later
> on the branch (`--staged` is empty after the commit, so it reports `0 file(s) checked`: an honest
> answer to a question you did not mean to ask). It runs in CI (`security.yml`, `--all`) and, once
> husky hooks are installed (`#672` — `core.hooksPath` is unset in a fresh checkout, so the hooks are
> inert until then), in `.husky/pre-commit` (`--staged`) and `.husky/pre-push` (`--diff`).
> ⚠️ CI grades the TREE: the add-then-delete-in-one-PR class above is covered by `--diff` locally,
> not by the CI job, because it needs the history a shallow checkout does not carry.
>
> ⚠️ **THE RESIDUAL, STATED RATHER THAN IMPLIED.** Deleting a file from this repo does not
> unpublish it: the content remains in the git history and in any clone. Removing it from the
> *history* is a separate decision with its own cost (every sha in the tracker changes), and it
> is the owner's to make — `tortoise#15536` records it as **not decided**. Do not rewrite
> history to tidy a leak; raise it.

## Contribution license note

This project follows the pattern used by MariaDB (the BSL originators) for
receiving outside contributions into a BSL-licensed codebase.

By submitting a pull request or patch, you agree that your contribution is
donated under one of:

1. the **BSD 3-Clause License** (the "New BSD" license), with the following
   statement in the PR description:

   > I donate this contribution to the Tortoise project under the BSD
   > 3-Clause License.

   (BSD-3 is compatible with both the current BSL terms and the future MPL 2.0
   conversion, so the project can continue to use your code after the Change
   Date), or

2. dedicated to the **public domain** (CC0 / "no rights reserved"), with the
   same statement style, or

3. a **Contributor Agreement** with Premise Labs (for regular/large
   contributors — ask first).

### Developer Certificate of Origin (DCO)

Every commit in a pull request must also carry a `Signed-off-by:` trailer — add
it with `git commit -s`. That trailer certifies the
[Developer Certificate of Origin](https://developercertificate.org): that you
wrote the contribution, or otherwise have the right to submit it under the
project's license. It is the durable, auditable record of your grant, because it
lives in the commit in git history; the PR-description checkbox does not. The
sign-off **supplements** the BSD-3 donation statement above rather than
replacing it, and it is not a Contributor License Agreement. If you forget it,
`git commit -s --amend` fixes the last commit and `git rebase --signoff <base>`
signs off a whole branch.

## Review & merge policy

- Outside contributions are **untrusted code**: every PR goes through normal
  review + CI and is merged only by a maintainer. Nothing is auto-merged.
- Be patient — this is a small team and inbound flows through a triage queue.
- If your PR arrives without a linked issue, expect it to be closed with a
  pointer and queued rather than reviewed immediately.

## Code of conduct

Be constructive and respectful. This is a research-grade engine — questions
about design decisions are welcome in Discussions.
