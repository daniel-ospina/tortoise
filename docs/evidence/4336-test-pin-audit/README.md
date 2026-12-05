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
- any document declaring itself canonical (`canonical: true` frontmatter / a named manifest)

**Explicitly NOT canonical** (so their tests are pins): `ONTOLOGY-CHANGELOG.md`; recorded
UX/architecture decision documents; ordinary docs, docstrings, comments, prose, line numbers,
formatting.

---

## Part A — the finding that matters most: what actually protects the canonical set today?

**Nothing protects it as a permission.** Verified on `main` at `ad4cedfb74`:

| instrument the issue expects | present in tortoise? | evidence |
|---|---|---|
| an owner-approval token gate on canonical paths (T4) | **NO** | no `canonical_path` / owner-approval gate in `tools/` or `.github/scripts/`; the only `approval` hits are review attestations, not content permission |
| `canonical: true` frontmatter | **NO** — zero files | `rg -l '^canonical:\s*true' --glob '*.md'` → no matches |
| `CODEOWNERS` | **NO** | neither `.github/CODEOWNERS` nor `CODEOWNERS` exists |
| a named manifest gating the tool roster | **YES** | `config/surface-manifest.yml` + `tools/surface-guard.py` + `tools/surface_manifest.py check` — but see the caveat below |
| content pins over the canonical docs | **YES, fragmentarily** | the census holds **4** rows over `docs/ONTOLOGY.md`, **7** over `docs/INGEST_CONTRACT.md`, **11** over `docs/product/beta-sdk-surface.md` and **10** over the MCP/SDK roster docs — and **0** over `STORAGE-ARCHITECTURE.md`, whose real pin the scanner misses (see `unverified`) |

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

The population is mechanical, not grep-shaped. `tools/audit_doc_pins.py` (added in this PR) parses each
test file with the `ast` module and reports a row only when **both** hold:

1. a test **reads a file git tracks** as a document (`.md`/`.rst`/`.txt`) or as source text
   (`.py`/`.sh`/`.yml`) — the binding is `read_text()` / `open()` on a path literal, or a name bound to
   a tracked path;
2. an **`assert` constrains that bound value** — substring, equality, count/bound, line index, shape
   method (`startswith`, `splitlines`, …), path test (`exists`), or an aggregate (`len`, `all`).

That excludes the two shapes a text grep gets wrong, and both were observed and excluded here:

- a `.md` string in a **comment or docstring** (not an AST literal operand);
- a **temp artifact the test wrote itself** (`$RUNNER_TEMP/deploy-api-alert-body.md`,
  `$STUB_TMP/searched.txt`) — 48 such rows in `.github/scripts/deploy-api-alert.test.sh` assert the
  *product's own generated output*. That is behaviour, not a document pin, and the shell scanner now
  refuses any `$`-rooted path.

```bash
# 1. the population primitives (how to see the candidate space)
git ls-files '*test*.py' 'tests/**' | grep -c '\.py$'   # 1,718 files
git ls-files '*test*.sh'                                 # 20 files

# 2. the report — the authoritative enumeration
uv run python tools/audit_doc_pins.py --by-file     # per-file rollup (for batching)
uv run python tools/audit_doc_pins.py               # every row, file:line
uv run python tools/audit_doc_pins.py --json        # machine-readable
uv run python tools/audit_doc_pins.py tests/foo.py  # one file
```

**Measured population at `ad4cedfb74`:** `763` rows across `185` files; of those, **`360` rows across
`78` files** assert a **document** (`.md`/`.rst`/`.txt`) — the tier this audit classifies — and `403`
assert **source text** (`.py`/`.sh`/`.yml`), left unclassified below (`unverified`). The file count is
the tool's own `--by-file` footer rather than a hand tally, so it is reproducible with the command
below — `--by-file` prints `763 rows across 185 files` at this head.

Two precision passes shrank the population, and both are part of the method rather than a
correction to it:

1. **A temp artifact the test wrote is not a document** (48 rows in `deploy-api-alert.test.sh`
   asserted the alert body the script had just generated — product output).
2. **A path handed to the product as INPUT is not a document read.** `test_ci_selection.py` passed
   a doc path to the CI selector and graded the selector's answer; the document was the *input*, so
   those 87 rows are behaviour. The scanner now distinguishes a name holding a document's **text**
   from a name holding its **address**, and a path binding produces a row only when the assertion
   grades the address itself (`exists` / `is_file`).

> `unverified`: the row count is a census of *this scanner's* rule. A pin the scanner cannot see — a
> test that reads a doc through a helper defined in another module, or through a shell function — is not
> in the count. Spot-checks of the largest files (below) found no such miss, but the scanner was not
> audited against an independent enumeration.

## Already authorised — not re-listed here

The docs-pin retirement programme already has two OPEN issues whose files are still on `main`, so their
deletions are **already authorised** and are **not** re-listed as fresh findings:

| issue | state | files it already authorises deleting |
|---|---|---|
| #15330 | **MERGED** | `tests/test_docs_citation_refs.py` (−818 lines) — **already gone from `main`** |
| [#15351](https://github.com/daniel-ospina/tortoise/issues/15351) | OPEN | `tests/test_12184_shifted_cites.py`, `tests/test_10000_cache_projection_cite_pin.py` (both still on `main`) |
| [#15355](https://github.com/daniel-ospina/tortoise/issues/15355) | OPEN | 7 files / 103 tests, of which the doc-shape family intersects this audit |

## Classification

**`360` doc rows classified** (one row per hit, each with a `why`):

| verdict | rows | what it means for the deletion lane |
|---|---:|---|
| **PIN** | **285** | delete — no owner permission is required to change this artifact |
| **CANONICAL** | **32** | **keep** — the test is not the gate; gate the PERMISSION |
| **UNCERTAIN** | **11** | do not touch — the specific question that would settle each row is named |
| **BEHAVIOUR** | **23** | scanner false positive — grades the product (installer output, selector answer), not a doc |
| **ALREADY-AUTHORISED** | **9** | excluded — #15351 / #15355 already authorise these files |

- `ROWS.md` — every row: `file:line · asserts · artifact · verdict · why`.
- `BY-FILE.md` — the same split per test file, for batching deletions.

The deletion work batches well: **`tests/test_paired_expansion_ab_2518.py` alone carries 63 PIN rows**
(pinning the prose of one research brief — 63 rows in this document tier, and 67 rows the tool reports
for the file in total, the other 4 being source-text rows over `tortoise/sdk.py`), and
`test_s3_prior_ablation.py` 29 (`README.md` + an architecture doc). Ten files carry 188 of the 285 pins.

### `BEHAVIOUR` exists because the scanner cannot read intent

The brief asks for `PIN|CANONICAL|UNCERTAIN`. A fourth label is reported rather than forced into those
three, because folding these rows into `PIN` would authorise deleting real coverage — the exact
category-A failure (`AGENTS.md`: deleting a test that guards a product behaviour is as bad as keeping a
false-PASS one). `tests/test_installer_agents_block_3429.py` is the clearest case: it runs the
installer and grades what the installer **wrote** into `AGENTS.md` (single block, idempotent second
run, foreign text preserved). The document is the product's output, not its subject.

## The canonical set as found — and how each member is protected

| canonical member | present? | protected by a test? | protected by a token gate? |
|---|---|---|---|
| `docs/ONTOLOGY.md` | yes — declares *"Status: LIVE — canonical"* | **yes, 4 rows** (`test_2350_validity_precision.py` ×3 + the owner-gate sentence in `test_doc_affiliation_frontmatter.py`) | **NO** |
| `docs/architecture/STORAGE-ARCHITECTURE.md` | yes | **0 rows in the census — a scanner gap, not an absent pin.** `tests/test_10191_record_move_doc_pin.py` derives a `## N.` section from that document and asserts the ruling lands in it, but binds the path through a module constant (`ROOT / _STORAGE`), which the scanner cannot fold | **NO** |
| MCP/SDK roster (`config/surface-manifest.yml`, `docs/product/canonical-mcp-tools.md`, `canonical-sdk-methods.md`, `mcp-sdk-surface.md`, `mcp-rename-table.md`, `bridge-table.md`) | yes | **yes — 10 document rows across 2 test files** (`bridge-table.md` 7, `canonical-mcp-tools.md` 2, `mcp-sdk-surface.md` 1, in `test_bridge_table.py` and `test_surface_manifest.py`), plus 5 source-text rows over `config/surface-manifest.yml` | **NO** (the manifest is a *drift* control) |
| public SDK contract (`docs/product/beta-sdk-surface.md`) | yes | **yes — 11 rows** | **NO** |
| public contract (`docs/INGEST_CONTRACT.md`) | yes | **yes — 7 rows** | **NO** |
| a doc declaring `canonical: true` | **none exist** | n/a | n/a |

**The `docs/ONTOLOGY.md` finding, stated plainly.** That file carries its own rule, in the file:

> CRITICAL RULE: no modification to this file is allowed without explicit approval of the exact
> changes by Daniel Ospina.

Nothing enforces it. The only machinery in the tree that touches that rule is
`tests/test_doc_affiliation_frontmatter.py:519`, which asserts **the sentence is still present** — a
prose pin guarding the existence of an approval *statement*, which cannot block any change and would
red if the sentence were reworded. So the owner's premise holds in the weakest possible form: **the
canonical set is protected by scattered content pins, and by no permission gate.** That is the
deletion lane's constraint (never delete CANONICAL rows) and simultaneously the reason this audit
does not finish Part A — the token gate remains unbuilt.

## Not classified — `unverified`

- **`403` source-text rows** (`.py`/`.sh`/`.yml`): docstring, comment and source-spelling pins. Real
  pins exist there (e.g. `assert "offline" in cli_src.lower()`), but the tier mixes them with genuine
  behaviour assertions over parsed configs and would need per-row inspection that this lane's budget
  did not cover. `uv run python tools/audit_doc_pins.py --json` enumerates them; they are **not**
  authorised for deletion by this document.
- **A pin the scanner cannot see**: a test that reads a document through a helper defined in another
  module, or through a shell function that `cat`s a tracked file. Spot-checks of the ten largest
  files found none, but the scanner was not validated against an independent enumeration.
- **A path composed from a module-level constant** (`_STORAGE = "docs/…"; (ROOT / _STORAGE).read_text()`)
  is resolved by neither the literal path nor the name-binding rule, so it produces **no row**. This is
  not hypothetical and it is not counted above: `tests/test_10191_record_move_doc_pin.py` (46 asserts
  over `docs/architecture/STORAGE-ARCHITECTURE.md`, `docs/ONTOLOGY.md`, `docs/INGEST_CONTRACT.md` and
  two epic docs) reports `0 rows`. Consequently `STORAGE-ARCHITECTURE.md` has **0 rows** in the census
  even though a live pin on it exists, and this document's claim of fragmentary content-pin coverage
  is a *floor*, not an inventory. The fix (constant folding in `resolve_document`) is a scanner change
  that would add rows needing their own verdicts, so it is out of scope here and tracked on
  #15400; until it lands the list must not be read as exhaustive.
