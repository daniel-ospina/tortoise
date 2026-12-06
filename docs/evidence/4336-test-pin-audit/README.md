---
title: "Test-pin audit — classifying every test that asserts prose or structure (#4336 Part A)"
type: evidence
domain: platform
doc_status: final
created: 2026-12-05
subjects.team: epistemic-team
aboutSubjects: tortoise test suite
aboutObjects: "agent-infra#4336, docs/ONTOLOGY.md, config/surface-manifest.yml, tools/audit_doc_pins.py"
---

# Test-pin audit — classifying every test that asserts prose or structure

**Spec:** [agent-infra#4336](https://github.com/daniel-ospina/agent-infra/issues/4336) (Part A) — approved by the owner.
**Scope of this lane:** produce the classification list only. **This lane deletes nothing.** A second
lane executes deletions from this list, because deleting a test is the one irreversible action here.

## The question every row answers

> **Is this a change an agent may not make without the owner?**
> **YES → CANONICAL → keep the test, and gate the PERMISSION (an owner-approval token), not the content.**
> **NO → it is a PIN → it should be deleted.**

**Canonical** means a path in the issue's canonical set, or a document that declares itself canonical:

- `docs/ONTOLOGY.md` — the approved types and predicates
- the storage-architecture document — `docs/architecture/STORAGE-ARCHITECTURE.md`
- the approved MCP/SDK tool roster — `config/surface-manifest.yml` + its documentation
- a public contract other things depend on
- any document declaring itself canonical (a `canonical: true` frontmatter, a named manifest, an in-file
  "this is the canonical document" sentence, or a `related[].note` naming it the canonical
  source/authority). ⛔ Read this clause as a CLASS, not as a probe for the frontmatter key alone: no
  markdown document carries `canonical: true` in its frontmatter (the row below measures zero). The
  only **file** in the tree that SETS it is `config/surface-manifest.yml`, in two per-tool entries —
  this page quotes the literal in prose, so a bare text grep hits it too, and a quotation is not a
  declaration — and that file is canonical by the named-manifest branch above. A
  reader who requires
  that key alone finds the set empty and judges the CANONICAL rows below unjustified — the two promise
  documents qualify by the sentence and the `note`, and a deletion lane that misses them deletes two
  owner-gated, customer-facing guards

**Explicitly NOT canonical** (so their tests are pins): `ONTOLOGY-CHANGELOG.md`; recorded
UX/architecture decision documents; ordinary docs, docstrings, comments, prose, line numbers,
formatting.

---

## Part A — the finding that matters most: what actually protects the canonical set today?

**Nothing protects it as a permission.** Verified on `main` at `ad4cedfb74`:

| instrument the issue expects | present in tortoise? | evidence |
|---|---|---|
| an owner-approval token gate on canonical paths (T4) | **NO** | no `canonical_path` gate exists. The only owner-approval machinery is the roster's approval **record** (`tools/surface_manifest.py::read_approval`, `tools/mcp_surface_approval.py`, `config/surface-manifest.yml` `approval_status`/`approval_principal`), which can refuse a RECORD but cannot refuse an addition — see the caveat below |
| `canonical: true` frontmatter | **NO** — zero files | `rg -l '^canonical:\s*true' --glob '*.md'` → no matches |
| `CODEOWNERS` | **NO** | neither `.github/CODEOWNERS` nor `CODEOWNERS` exists |
| a named manifest gating the tool roster | **YES** | `config/surface-manifest.yml` + `tools/surface-guard.py` + `tools/surface_manifest.py check` — but see the caveat below |
| content pins over the canonical docs | **YES, fragmentarily** | the census holds **4** rows over `docs/ONTOLOGY.md`, **7** over `docs/INGEST_CONTRACT.md`, **11** over `docs/product/beta-sdk-surface.md`, **7** over the MCP/SDK roster docs, **2** over `client/README.md`, **3** over the machine-consumed deploy contracts (`requirements.txt` + the two `.github/scripts/fly-*` ledgers), **2** over `docs/retention-and-deletion.md` and **1** over `docs/durability-posture.md` — 37 in all — and **0** over `STORAGE-ARCHITECTURE.md`, whose real pin the scanner misses (see `unverified`) |

**So the owner's premise holds only in its weakest form.** The canonical set is protected today by
*scattered content pins* — exactly the instrument `#4336` says is wrong: the pin freezes text, goes
stale, and enforces the stale snapshot. `docs/ONTOLOGY.md` declares **"Status: LIVE — canonical"** in
prose, so it *is* canonical by the issue's own test, and the only thing in the tree that would red a
silent agent edit to it is a handful of substring assertions in unrelated test files.

`config/surface-manifest.yml` is the one real gate, and it is a **drift control, not consent**: a change
that updates the code and the manifest together passes `surface-guard.py` and `surface_manifest.py
check`. It catches an *unrecorded* surface change and cannot distinguish an approved addition from an
unapproved one. A green run is not approval (`AGENTS.md`, "MCP/SDK Surface Approval").

**Therefore:** every CANONICAL row below is a *keep the test, but the test is not the gate* row. The
deletion lane must not delete them, and Part A's token gate remains unbuilt — this audit does not build
it.

---

## How the population was enumerated (reproducible)

The population is mechanical, not grep-shaped. `tools/audit_doc_pins.py` (added by #15399) parses each
test file with the `ast` module and reports a row only when **both** hold:

1. a test **reads a file git tracks** as a document (`.md`/`.rst`/`.txt`) or as source text
   (`.py`/`.sh`/`.yml`) — the binding is `read_text()` / `open()` on a path literal, or a name bound to
   a tracked path;
2. an **`assert` constrains that bound value** — substring, equality, count/bound, line index, shape
   method (`startswith`, `splitlines`, …), path test (`exists`), or an aggregate (`len`, `all`).

That excludes the two shapes a text grep gets wrong, and both were observed and excluded here:

- a `.md` string in a **comment or docstring** (not an AST literal operand);
- a **temp artifact the test wrote itself** (`$RUNNER_TEMP/deploy-api-alert-body.md`,
  `$STUB_TMP/searched.txt`) — 49 such rows in `.github/scripts/deploy-api-alert.test.sh` assert the
  *product's own generated output*. That is behaviour, not a document pin, and the shell scanner now
  refuses any `$`-rooted path.

```bash
# 1. the population primitives (how to see the candidate space)
git ls-files '*test*.py' 'tests/**' | grep -c '\.py$'   # 1,710 at this head (1,718 at ad4cedfb74, the population head)
git ls-files '*test*.sh'                                 # 20 files

# 2. the report — the authoritative enumeration
uv run python tools/audit_doc_pins.py --by-file     # per-file rollup (for batching)
uv run python tools/audit_doc_pins.py               # every row, file:line
uv run python tools/audit_doc_pins.py --json        # machine-readable
uv run python tools/audit_doc_pins.py tests/foo.py  # one file
```

**Measured population at `ad4cedfb74`:** `609` rows across `173` files; of those, **`256` rows across
`71` files** assert a **document** (`.md`/`.rst`/`.txt`) — the tier this audit classifies — and `353`
assert **source text** (`.py`/`.sh`/`.yml`), left unclassified below (`unverified`). The total is the
tool's own `--by-file` footer rather than a hand tally, so it is reproducible at `ad4cedfb74`, the head this
block measures — there `--by-file` prints `609 rows across 173 files`; the doc-tier split is a suffix filter over `--json`'s
rows, which is why only the first of the two figures has a footer that states it.

Three precision passes shrank the population, and all three are part of the method rather than a
correction to it:

1. **A temp artifact a shell test wrote is not a document.** `deploy-api-alert.test.sh` asserts the
alert body the script had just generated — product output. A text grep counts 49 such rows there; the
shell scanner refuses any `$`-rooted path and reports none.
2. **A path handed to the product as INPUT is not a document read.** `test_ci_selection.py` passed
a doc path to the CI selector and graded the selector's answer; the document was the *input*, so
those 5 rows are behaviour. The scanner distinguishes a name holding a document's **text**
from a name holding its **address**, and a path binding produces a row only when the assertion
grades the address itself (`exists` / `is_file`).
3. **A temp artifact a PYTHON test wrote is not a document either** — the same rule as (1), and the
one that mattered most. `report = tmp_path / "run-report.md"` then `assert not report.exists()` grades
a file the test itself created, but the basename also exists as a tracked document, so a leaf-name match
silently bound it to `docs/benchmarks/longmemeval-500q/run-report.md` and emitted a **PIN** row
authorising deletion of real output coverage — 12 such rows across `test_measure_ask_distilled.py`,
`test_ci_timing.py` and `test_spool_drain_rehearsal.py`, plus 3 `CANONICAL` rows crediting
`docs/product/bridge-table.md` with protection it never gave and 12 `BEHAVIOUR` rows for a temp
`AGENTS.md` an installer had written. Scratch names (`tmp_path`, `tmpdir`, `tmp_path_factory`,
`tempfile`) are now recorded before any resolution and transitively, so the leaf fallback cannot reach
them.

> `unverified`: the row count is a census of *this scanner's* rule. A pin the scanner cannot see — a
> test that reads a doc through a helper, or through a shell function — is not in the count, and one
> such miss is **known**: `docs/architecture/STORAGE-ARCHITECTURE.md` is read through a local helper or
> a module constant, so it shows **0** rows here while the file does carry content pins. Treat a `0`
> as "the scanner could not see it", never as "nothing protects it".

## Already authorised — not re-listed here

The docs-pin retirement programme's authorisations are **spent, not pending**: PR #15355 **merged on
2026-12-06** and deleted the 11 modules it listed. All **9** `ALREADY-AUTHORISED` rows in `ROWS.md`
sit in **four** of those modules (`test_evidence_8503_claims.py` 5, `test_10554_remeasurement_claims.py`
2, `test_memory_md_hygiene.py` 1, `test_blog_authoring_doc.py` 1 — counted from `ROWS.md`), and all
four are **gone from `main`** (`git cat-file -e origin/main:tests/<file>.py` fails for each). The
bucket is therefore resolved history.

The live census on `main` is **245 rows over 67 files**, measured by re-running
`tools/audit_doc_pins.py --json` in a worktree at `origin/main` (`f999d92e72`): 11 fewer than this
snapshot — those 9 rows, plus 2 in `test_ci_selection.py` whose doc-pin cases #15355 removed from a
module it kept.

| issue | state | what it authorised |
|---|---|---|
| #15330 | **MERGED** | `tests/test_docs_citation_refs.py` (−818 lines) — **already gone from `main`** |
| [#15351](https://github.com/daniel-ospina/tortoise/issues/15351) | **CLOSED — superseded by #15355** (2026-12-06; `set(#15351) − set(#15355) = ∅`) | its two files, `tests/test_12184_shifted_cites.py` and `tests/test_10000_cache_projection_cite_pin.py`, are carried by **#15355**, which lists both — the authorisation survives, the attribution moves |
| [#15355](https://github.com/daniel-ospina/tortoise/issues/15355) | **MERGED 2026-12-06** | 11 files / 103 tests deleted whole (its own tally: "103 of the functions were in the 11 deleted files"), plus 6 reduced — the 9 rows below are in four of the deleted modules, so they now describe files that no longer exist |

## Classification

**`256` doc rows classified** (one row per hit, each with a `why`):

| verdict | rows | what it means for the deletion lane |
|---|---:|---|
| **PIN** | **189** | delete — no owner permission is required to change this artifact |
| **CANONICAL** | **37** | **keep** — the test is not the gate; gate the PERMISSION |
| **UNCERTAIN** | **14** | do not touch — the specific question that would settle each row is named |
| **BEHAVIOUR** | **7** | scanner false positive — grades the product, not a doc |
| **ALREADY-AUTHORISED** | **9** | excluded — #15355 authorised these files and **merged 2026-12-06**, deleting all four of the modules these rows sit in (the bucket is resolved history; #15351 is CLOSED, superseded by it, and never listed them) |

- `ROWS.md` — every row: `file:line · asserts · artifact · verdict · why`.
- `BY-FILE.md` — the same split per test file, for batching deletions.

The deletion work batches well: **`tests/test_s3_prior_ablation.py` carries 29 PIN rows**, then
`test_curation_11469.py` 18 and `test_s4_reeemit_tax.py` / `test_ax_write_eval.py` 16 each. The ten
files carrying the most PIN rows carry 128 of the 189 pins (counted from the `PIN` column, not from
the largest row counts — `test_bridge_table.py` has many rows and none of them is a pin).

### `BEHAVIOUR` exists because the scanner cannot read intent

The brief asks for `PIN|CANONICAL|UNCERTAIN`. A fourth label is reported rather than forced into those
three, because folding these rows into `PIN` would authorise deleting real coverage — the exact
category-A failure (`AGENTS.md`: deleting a test that guards a product behaviour is as bad as keeping a
false-PASS one). `tests/test_ci_selection.py` is the clearest case: it hands the CI selector a document
**path** and grades the selector's **answer**, so the document is the input and the test's subject is
the selector; the 12 installer rows that used to sit here have left the census entirely, because the
`AGENTS.md` they graded was one the installer had written into `tmp_path`.

## The canonical set as found — and how each member is protected

| canonical member | present? | protected by a test? | protected by a token gate? |
|---|---|---|---|
| `docs/ONTOLOGY.md` | yes — declares *"Status: LIVE — canonical"* | **yes, 4 rows** (`test_2350_validity_precision.py` ×3 + the owner-gate sentence in `test_doc_affiliation_frontmatter.py`) | **NO** |
| `docs/architecture/STORAGE-ARCHITECTURE.md` | yes | **0 rows in the census — a scanner gap, not an absent pin.** `tests/test_10191_record_move_doc_pin.py` derives a `## N.` section from that document and asserts the ruling lands in it, but binds the path through a module constant (`ROOT / _STORAGE`), which the scanner cannot fold — and that module is one of the 11 PR #15355 deleted on 2026-12-06. Witnesses that survive on `main` are invisible for a different reason, measured: `tests/test_references_boundary_5213.py:236` reads the document, and `resolve_document` resolves that path fine — what the scanner cannot follow is the slice the asserts grade (`section = doc[start:end]`), a derived name it never binds, so that file yields 2 rows, both over `graph-scripts/backfill_references.py` and none over the document it reads; `tests/test_9397_about_edge_properties.py:1869` is a second such witness, and constant folding (#15400) recovers neither. ⛔ That file is **NOT** covered by this list in either direction, and **nothing authorises deleting it**: #15351 names `docs/architecture/STORAGE-ARCHITECTURE.md` under its own **"Not touched"**, and #15355 — the PR that superseded it, **merged 2026-12-06** — deletes test modules and never that document (it is named in neither its body nor its review comments, and the file is still on `main`). Do not delete it without an owner ruling | **NO** |
| MCP/SDK roster (`config/surface-manifest.yml`, `docs/product/canonical-mcp-tools.md`, `canonical-sdk-methods.md`, `mcp-sdk-surface.md`, `mcp-rename-table.md`, `bridge-table.md`) | yes | **yes — 7 document rows across 2 test files** (`bridge-table.md` 4, `canonical-mcp-tools.md` 2, `mcp-sdk-surface.md` 1, in `test_bridge_table.py` and `test_surface_manifest.py`), plus **1 source-tier row** over `config/surface-manifest.yml` (`test_sdk_surface_declaration.py:548`) | **NO** (the manifest is a *drift* control) |
| public SDK contract (`docs/product/beta-sdk-surface.md`) | yes | **yes — 11 rows** | **NO** |
| public contract (`docs/INGEST_CONTRACT.md`) | yes | **yes — 7 rows** | **NO** |
| client contract (`client/README.md`; NOT `docs/client-server-split.md`) | yes — `client/pyproject.toml:32` ships it | **yes — 2 rows** (`test_mcp_bridge.py:89,92`) | **NO** |
| machine-consumed deploy contracts (`requirements.txt`, `.github/scripts/fly-managed-secrets.txt`, `.github/scripts/fly-secret-mitigations.txt`) | yes | **yes — 1 row each**: `test_deploy_workflow.py:13259`, `test_health_build_identity_10447.py:447`, `test_fly_secret_drift.py:7746`. CANONICAL because the document is not prose an agent may edit freely: `requirements.txt` is GENERATED from `uv.lock` and the assertion is the pre-merge parity gate for it; the `.github/scripts/fly-*` ledgers are read by `check-fly-secret-drift.py` (an UNDECLARED name blocks later deploys) and by `deploy-hosted.yml`, which filters `ARGS` by the mitigations list | **NO** (the assertions gate the FILE, not the permission to change the deployment) |
| self-declared canonical retention promise (`docs/retention-and-deletion.md`) | yes — says "**This is the canonical document.**" and carries `note: Canonical source of truth … (owner ruling 2026-09-18)`; the repo's guard names it `CANONICAL_DOC` | **yes — 2 rows** (`test_retention_promise.py:383`, `test_8474_ontology_record.py:108`) | **NO** |
| self-declared durability authority (`docs/durability-posture.md`) | yes — frontmatter `related[].note: "Canonical durability authority (design round §6)."`, and `CANONICAL_DOC_REL` in its own guard | **yes — 1 row** (`test_rebuild_config_preservation.py:1193`) | **NO** |
| a doc declaring `canonical: true` | **none exist** | n/a | n/a |

⚠️ The table is the WHOLE canonical set, not a sample: its rows sum to **37**, which is exactly the
bundle's CANONICAL verdict count, and it covers all **12** artifacts `ROWS.md` marks CANONICAL. An
earlier cut listed 7 members and summed to 31 — it omitted the three deploy contracts above, the one
omission a deletion lane could act on wrongly, because they read as "not canonical" only by being
absent from a table headed "The canonical set as found".

A member is here only on a ground another member does not share. `docs/client-server-split.md` is
**not** one: it ships nowhere and its only distinguishing property — being cited by
`tools/ci_selection.py` (its guarded-surface entry) and `validation/check-license-surface.py` — is shared by 36 rows this
audit calls PIN, so registration cannot ground CANONICAL without also grounding those. Its four rows
are therefore **UNCERTAIN**, with that question named, rather than kept on a criterion their sibling
rows refute.

**The `docs/ONTOLOGY.md` finding, stated plainly.** That file carries its own rule, in the file:

> CRITICAL RULE: no modification to this file is allowed without explicit approval of the exact
> changes by Daniel Ospina.

Nothing enforces it. The only machinery in the tree that touches that rule is
`tests/test_doc_affiliation_frontmatter.py:520` (the read is on `519`), which asserts **the sentence is still present** — a
prose pin guarding the existence of an approval *statement*. That row is **CANONICAL** because the
document it protects is owner-gated, and it is *also* the best illustration of the gap: as an
instrument it cannot block any change, and it would red if the sentence were reworded. So the owner's
premise holds in the weakest possible form: **the canonical set is protected by scattered content
pins, and by no permission gate.** That is the deletion lane's constraint (never delete CANONICAL
rows) and simultaneously the reason this audit does not finish Part A — the token gate remains unbuilt.

## Not classified — `unverified`

- **`353` source-text rows** (`.py`/`.sh`/`.yml`): docstring, comment and source-spelling pins. Real
  pins exist there (e.g. `assert "offline" in cli_src.lower()`), but the tier mixes them with genuine
  behaviour assertions over parsed configs and would need per-row inspection that this lane's budget
  did not cover. `uv run python tools/audit_doc_pins.py --json` enumerates them; they are **not**
  authorised for deletion by this document.
- **A pin the scanner cannot see**: a test that reads a document through a helper defined in another
  module, or through a shell function that `cat`s a tracked file. The STORAGE case below is the
  confirmed instance, so this caveat is not hypothetical.
- **A pin the scanner cannot follow past a derived name.** Three shapes, each measured, and none of
  them is closed by a change this bundle names:
  - a **module-level constant** — `_STORAGE = "docs/…"; (ROOT / _STORAGE).read_text()`.
    `_literals()` walks only `ast.Constant`, so the read resolves to nothing; that class is what
    #15400 tracks. The measured instance, `tests/test_10191_record_move_doc_pin.py` (38 assert
    statements over `docs/architecture/STORAGE-ARCHITECTURE.md`, `docs/ONTOLOGY.md`,
    `docs/INGEST_CONTRACT.md` and two epic docs, `0 rows`), was deleted by PR #15355 on 2026-12-06.
    ⛔ And folding the constant is **necessary but not sufficient**: its asserts grade
    `at = text.find(…)` and `headings = list(re.finditer(…))` (`:120-127`), derived names `bind()`
    never records — so the fold alone adds no row for this document.
  - a **derived name** — the shape live on `main` today. `tests/test_references_boundary_5213.py:236`
    reads `(_ROOT / "docs/architecture/STORAGE-ARCHITECTURE.md").read_text(…)`, and
    `resolve_document` resolves that path correctly; the asserts then grade
    `section = doc[start:end]`, a slice-derived name nothing binds, so that file yields 2 rows, both
    over `graph-scripts/backfill_references.py` and none over the document it reads.
    `tests/test_9397_about_edge_properties.py:1869` is a second instance (the section is derived at
    `:1874`).
  - a **read path passed in as a parameter or loop variable** (`_doc(path)`,
    `(ROOT / path).read_text()`) — no literal and no bound name, so likewise no row; the `_doc(path)`
    reads in `tests/test_9397_about_edge_properties.py` are of this shape.

  So `STORAGE-ARCHITECTURE.md` has **0 rows** in the census while live pins on it exist, and this
  document's claim of fragmentary content-pin coverage is a *floor*, not an inventory. The scanner
  fix would add rows needing their own verdicts, so it is out of scope here — #15400 covers the first
  shape alone, and the other two have no tracked change; until they do, the list must not be read as
  exhaustive. ⛔ And that file is **not** covered
  by this list in either direction, and **nothing authorises deleting it**: #15351 names it under its
  own "Not touched", and #15355 — the PR that superseded it, **merged 2026-12-06** — deletes test
  modules, never that document (its body and its review comments name it nowhere, and the file is
  still on `main`). A lane must not delete it without an owner ruling, because this list classifies
  rows, not whole files.
- **A row whose document cannot be resolved is WITHDRAWN, not guessed.** The leaf tie-break used to
  pick the SHORTEST tracked path sharing a basename. Measured on the previous head, that fired on
  **77 doc rows**, and it made `docs/epics/2026-08-24-test-db-migration/research-brief.md` read as the
  most-pinned document in the repo (66 rows) when **no test reads it at all**, while the four
  `docs/research/*/research-brief.md` files that really are pinned read as unpinned. The `artifact`
  cell is the only evidence a verdict rests on, so an unresolvable document is now **no row at all**:
  those 77 are withdrawn (PIN 68, BEHAVIOUR 6, UNCERTAIN 3) and are **not authorisations**. What that
  closed is the tie-break; it does not make the column a measurement, see the caveat below.
- **The `artifact` column is a resolved path, and one residual class still degrades to a leaf.**
  `(BUNDLE / "README.md").read_text()` — where the directory is held in a NAME, not a literal —
  resolves to the root `README.md` (it is a tracked path, so the join step finds it). **47 rows still
  name a bare basename**, and that splits: **42** degrade to a leaf that is not the document read
  (evidence-bundle and tool READMEs, and one `AGENTS.md` the installer wrote into `tmp_path`), while
  **5** are the CORRECT root file (`requirements.txt` 1, `AGENTS.md` 2, `MEMORY.md` 1, `README.md` 1)
  and need no re-derivation. They are classified on the same reasoning as their true document — all
  prose, no canonical-set member — so no verdict flips *today*, but that is a property of this
  population, not of the instrument. **The deletion lane must therefore re-derive `artifact` from the
  source for any row it acts on**, and treat a bare-basename cell as unverified. Two rows that DID
  matter were corrected here: `test_mcp_bridge.py:89,92` resolve to `client/README.md` (a shipped
  client contract — `client/pyproject.toml:32`), and are **CANONICAL** rather than PIN. The same
  assertion also reads `docs/client-server-split.md`, whose own four rows are `126/164/198` plus
  `test_client_status_vocabulary.py:324` — those are **UNCERTAIN**, not CANONICAL, because the only
  ground they offer is shared by 36 rows this audit calls PIN.
  `_is_text_read()` now resolves the path expression instead of the whole call (the encoding kwarg was
  treated as a path literal) and the JOIN is tried before any single literal, which corrected 11 rows
  off the root `README.md`. The name-held residual is #15400.
- **The scanned population is the test tree minus five directories.** `repo_files()` globs
  `tests/test_*.py` / `tests/*_test.py`. The first is PREFIX-anchored at `tests/`, so it never reaches
  `tests/<subdir>/test_x.py`; the second does cross directories (git's wildmatch lets a `*` span `/` —
  measured: `git ls-files 'tests/*e2e*'` returns 83 files, 67 of them inside `tests/e2e/` and the rest
  at `tests/` level), but no file in a
  subdirectory is named `*_test.py`, so it contributes nothing there. That leaves `tests/bench/` (4),
  `tests/e2e/` (48), `tests/eval/` (28), `tests/longmem_eval/` (19) and `tests/mini_beir/` (1) never
  opened — **100 test-shaped tracked files outside the scan set**, holding **11 rows, 5 of them
  doc-tier** (measured by running the scanner over the widened globs at `ad4cedfb74`: 609 → 620 rows;
  at this head the same run is 582 → 593, the same 11 rows and 5 doc-tier, because the scanner's own
  population moves with the test tree).
  The named `tests/integration/` a previous revision of this paragraph listed does not exist at this
  head, so that list named a directory the tree does not have, and the excluded count it stated was
  one short of the 100 the widened globs actually open; the "wildmatch does not cross `/`" reason it
  gave is wrong too — neither glob reaches those files, for the reason stated above.
  The `609 / 256` figures above are therefore the population this tool scans, not the whole test tree,
  and the candidate primitive printed above counts more files than it opens. Tracked on #15400, which
  also records why the wider glob is not shipped alone: those 5 rows would all be mis-credited to the
  root `README.md` until the constant folding lands.
