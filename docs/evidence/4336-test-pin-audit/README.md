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
| content pins over the canonical docs | **YES, fragmentarily** | the rows below show `docs/ONTOLOGY.md` (16 assertions), `STORAGE-ARCHITECTURE.md` (4) and the surface docs asserted by substring |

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

**Measured population at `ad4cedfb74`:** `2444` rows across `321` files; of those, **`616` rows across
`110` files** assert a **document** (`.md`/`.rst`/`.txt`) and `1828` assert **source text**
(`.py`/`.sh`/`.yml`).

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

See the table in the PR body (and `ROWS.md` next to this file) — one row per hit, with `why`.
