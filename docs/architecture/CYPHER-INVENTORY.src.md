---
title: "The Cypher surface, inventoried by shape — and a differential harness that can fail (#13098)"
type: architecture
domain: platform
doc_status: draft
created: 2026-11-17
updated: 2026-11-17
issue: "#13098"
subjects.team: epistemic-team
aboutSubjects: Cypher surface, FalkorDB, Postgres record, differential testing, Cypher→Postgres migration
aboutObjects: SEARCH-ARCHITECTURE.md §3 / §6.2 / §6.3, #13082, #13083, #13099, #12458, #7879, #7970, #12894
---

# The Cypher surface, inventoried by shape (#13098)

**Issue:** [#13098](https://github.com/daniel-ospina/tortoise/issues/13098) · **Roadmap:** `#13082`
phase 1 · **Tools:** `tools/cypher_inventory.py` (the census) and `tools/cypher_diff_harness.py`
(the differential harness) · **Companion lane:** `#13083` classifies **shapes** by their readers;
this document classifies **statements**.

---

## 0. The numbers, first

| what | count |
|---|---|
| product surface (`tortoise/**/*.py`, test modules excluded) | **329** files scanned |
| files carrying at least one statement site | **105** |
| **statement sites (this census)** | **1337** |
| of those, shape **`plain`** — no traversal, no adjacency, no fulltext, no EP | **886** (599 read, 287 write) |
| **`plain` READS — the migration candidates** | **599** |
| `adjacency` (edge pattern, fixed length) | 294 |
| `ep` (the epistemic scalars) | 32 |
| `traversal` (variable length) | 3 |
| `fulltext` | 2 |
| `ddl` | 17 |
| `unresolved` (statement not statically resolvable) | 103 |
| non-Cypher door calls (excluded from every shape total) | 275 |
| **AST door calls** = census + non-Cypher | **1612** |

> **The finding, with its count: 599 of 1337 product statements (44.8 %) need none of the
> four graph-only capabilities.** They are lookups, listings, filters, aggregates and ordered reads —
> and they are served from a store that costs ~584× as much per GB as the record (`#13082`). That is
> not an adjective; it is 599 statements.

---

## 1. Why the count had to be re-measured

`#13098`'s body cites **3,015 Cypher statements across 123 files** from "the archaeology". Four
figures for this surface were already published, and
`docs/epics/2026-10-10-7879-postgres-record/01-test-design.md:71` records that the first two **must
not be compared or summed** because their units differ:

| source | figure | unit | method |
|---|---|---|---|
| `#7879` / `#7970` | 1,074 sites / 57 files (`697` anchored + `377` whole-graph) | read sites | **unpublished** |
| re-derivation attempt | 1,525 literals / 89 files | string literals | different unit, explicitly not comparable |
| `#12894` D-01 | 458 / 50 files | mutating `.query(` sites | one regex over source |
| `#13082` / `#13098` body | 3,015 / 123 files | "Cypher statements" | **no published method** |

**None of the four is reproducible from this tree, and 3,015 does not reproduce from any predicate in
`tools/cypher_inventory.py`.** The two numbers this tool can produce, each with a method that is in
the box, are:

| mode | statement sites | files | note |
|---|---|---|---|
<<<<<<< HEAD
| product surface (this census) | **1337** | **105** | `tortoise/**/*.py`, test modules excluded |
| every tracked surface (`--all-surface`) | **9,288** | **877** | tests, `graph-scripts/`, `archive/`, `eval/`, `docs/`. ⛔ **RE-DERIVED at `a7baa98d05`'s OWN tree** — `--all-surface --json` reads **9,219 / 855 / 2,553** (sites / carrying files / scanned `.py`) when run on `a7baa98d05` itself (extracted with `git archive`, indexed, then run), and `git ls-tree -r --name-only a7baa98d05 \| grep -c '\.py$'` independently reads **2,553**. ⛔ **The merged-tree half is `9,228 / 857 / 2,555`, and it is taken at `b143bcacd1b6`** — `feat(14232): POST /v1/sessions ACKs inside the budget and extracts behind it`, landed as PR #14261 — and it CARRIES `a7baa98d05` and scans 2,555 `.py` (`git merge-base --is-ancestor a7baa98d05 b143bcacd1b6` → 0; `git ls-tree -r --name-only b143bcacd1b6 \| grep -c '\.py$'` → **2,555**). ⛔ A ref count was DELETED here (it read `325`): it is not a measurement but a read of the fleet's live ref population — measured **515 / 517 / 518** within one session — so it cannot be re-derived by a reader, and the `is-ancestor` probe above already carries the evidence it was offered for. Measured by extracting that tree (`git archive` + `git add -A -f`) and running `--all-surface --json` on it: **9,228 / 857 / 2,555**, against **9,219 / 855 / 2,553** on `a7baa98d05`'s own tree — so the delta is **+9 sites / +2 carrying files / +2 scanned files**. ⛔ **It is NOT a merge-parent reading, and that is why the narrower search that withdrew it was wrong**: the only two MERGES carrying that base and scanning 2,555 `.py` (`40bc2fde28a7` and its `merge(14038)` sibling — whose sha ⛔ is NOT named here, because it was force-pushed over and no ref on `origin` resolves it) read **9,220 / 856 / 2,555**, and the pair branch's own merge of that base (`a195295fe547`, `integration/pair-14140-14220` — ⛔ NOT `…-14232`, which is not a ref here) reads **9,219 / 855 / 2,556**. A search restricted to merges cannot see the squash commit they were integrating, so "no reachable tree reproduces it" was a claim wider than its evidence; the tree is NAMED here rather than inferred (`#14625` review, P1/P2). ⛔ **The triple it carried until now — `8,889 / 772 / 2,171` — was NOT that tree's reading**: `2,171` belongs to an older `main` (`a6c95425fba7` reads **2,173** `.py`), so the sha label had been re-pointed without re-measuring the reading and the `+339 / +85 / +384` it concluded measured no pair of trees at all (`#14625` review, P2). Every later re-cut in this cell names its own tree, which is why the reading to trust is the LAST one at the head you ship, not this one. ⛔ **OVERRIDES:** grading every stated figure in CI — the convergent default (extract the numeric claims, recompute them, fail the build when they drift; this document does exactly that for the 25 census pins) — this row is left UNPINNED on purpose, because its population includes `tests/` and a pin would red an unrelated PR for a number this document does not rest on. A dated measurement (at THIS merged head), NOT a pin, and deliberately so: this population includes `tests/`, so it moves on any test edit and a pin on it would red an unrelated PR for a number this document does not rest on (`#13098` review P2 — it has read 8,791 / 8,908 / 8,935 / 8,939 / 8,950 / 8,964 / 8,979 / 9,008 / 8,994 / 9,055 / 9,058 / 9,077 / 9,082 / 9,097 / 9,110 / 9,132 / 9,134 / 9,150 / 9,170 / 9,186 here, and only `9,208` reproduces at this tree — the **2,549** files it scans are `main`'s **2,547** at this merge (`0467ba329d7`) plus this PR's TWO added files (`tortoise/projection_worker.py`, `tests/test_14185_projection_worker.py`), neither of which carries a site, so `files_with_sites` is **854** at BOTH trees (re-measured after the merges of `2c0d66e2ec`, `69908d006b` and `1b0db0489408` — TWO of which grew it (`2c0d66e2ec` added 2 `.py` files, `1b0db0489408` added 2) and one of which added NONE (`69908d006b`'s `.py` diff is three modifications and no addition, so it grew nothing: an earlier cut of this row said so and that qualifier was lost in a re-cut, which is why it is restored here rather than dropped); the row read 2,539 before the last of those, which is why the figure is re-derived rather than carried) — `tests/` included, which is why these numbers move on a test edit. ⛔ RE-DERIVED, not carried: an earlier revision of this row stated 9,186 / 849 / 2,533 with `main` at 2,527, and all four were stale by the time the branch merged — measured with `uv run python tools/cypher_inventory.py --all-surface --json` at this head, which is the only thing that answers it (the pin cannot: this row is deliberately unpinned). That cut's delta was **+20 sites and +5 carrying files**, enumerated rather than counted, per file with the tool's own parser: `tortoise/outside_view.py` 3, `tortoise/resident_pin.py` 3, `tests/test_14012_outside_view.py` 9, `tests/test_14012_resident_pin.py` 3 and `tests/test_14012_resident_cli.py` 2 — the sixth added file, `tools/resident.py`, carries none. ⛔ RE-MEASURED AGAIN, and the previous cut of this very sentence is the proof the re-derivation rule is load-bearing: it read `+17` / `…outside_view.py` 8 / `+11 added files` — an enumeration summing to 19 beside a claimed delta of 17 — because the sites/files pair had been re-measured while the enumeration and the scanned-file count had not. Every figure here is now `--all-surface --json`'s own output at the head that ships, per file, and `git ls-tree`'s `.py` count for the file delta (⛔ the six files marked "this lane's" above were NOT this lane's: they went to `main` in `e74cf1d13d` (#14161), which took `main` from **2,535** at `dea00903b50f` to 2,541; the merge parent `b4da1f5c01` read **2,542**, `main` had moved to **2,547** by this re-cut's merge base `0467ba329d7`, and this branch adds exactly TWO scanned files — measured by `--all-surface` at each tree, not the eleven an earlier cut claimed). ⛔ **RE-MEASURED A FOURTH TIME at this re-cut's merge (`#14222`, merged with `origin/main` `0467ba329d7`)** — the base this merge actually took, and its merge-base with this head. The previous cut named `5e83c2a2f697`, which is now one base behind: `main` added **TWO** `.py` files between them (`git diff --name-status 5e83c2a2f697 0467ba329d7 --diff-filter=A -- '*.py'` → `tools/extractor_cost_measure.py`, `tests/test_extractor_cost_measure.py`), which is exactly why the scanned-file count moved **2,545**→**2,547** while `sites` **9,208** and `files_with_sites` **854** are unchanged — neither new file carries a statement, so it joins the scanned population without joining the carrying one. Every figure below was re-derived at the base that shipped. ⛔ **The Appendix was RED on the PREVIOUS base (`70fbd1a27dd5`) — and `main` had ALREADY repaired it before this merge, so the attribution matters.** The earlier cut of this sentence named `main` as the red one, and at the base this row now names (`0467ba329d7`) that is false: measured `70fbd1a2`'s committed table against `main`'s, **400** rows differ and **378** of them are `tortoise/sdk.py` (of **386** cited sdk.py rows) — that is `main` RE-CUTTING the staleness its own `sdk.py` growth had created, and `tortoise/sdk.py` reads 62,785 lines at BOTH trees, so the 62,764 → 62,785 growth that caused it predates both. At `0467ba329d7` `main`'s table is GREEN, because `main`'s own `--markdown` re-cut shipped with it: measured `main`'s table against this branch's table **at that cut** (`0467ba329d7`'s own head, not the head you are reading), **exactly ONE** row differed — the single `tortoise/monitoring.py` row for `_probe_once._run_query`, which sat at `:4823` on `main` and moved when this branch changed that file — so this merge's regeneration repairs that ONE row, not 378, and the earlier "**379**" figure (which counted the same row against the pre-re-cut base) does not describe this head. ⛔ `--check` stays GREEN over all of it, because the pins are scalars and an insertion is not a new statement. (An earlier cut of this row named `10e51693f1`: it is an ANCESTOR of that base, **twelve** commits behind it (`git rev-list --count 10e51693f1..0467ba329d7` = 12), and the figure DID move — it reads **2,545** scanned files (`git ls-tree -r --name-only 10e51693f1 \| grep -c '\.py$'`), not 2,547, because the two `extractor_cost_measure` files postdate it — but a reader who re-derives at the newer sha re-derives at the tree that shipped, which is the only base this rule accepts.): `main` alone reads **9,208 / 854 / 2,547** and the merged tree reads **9,208 / 854 / 2,549** — sites and carrying files IDENTICAL at both trees, which is what a module that issues no Cypher must do, and the two extra scanned files are this PR's own. The number beside this row names the tree it does — and at THIS row's tree, `38f2ab7fc594` merged into a branch that merges `#14263`'s relation-PAIR leg, `--all-surface --json` reads **9,219 / 855 / 2,551** against **9,211 / 854 / 2,549** measured by running the same tool in a detached worktree AT `38f2ab7fc594` (so neither figure is arithmetic on the other); the `+8` sites, `+1` carrying file and `+2` scanned files are this branch's own, enumerated per file by the tool's parser: `tortoise/sdk.py` **1** (`_endpoint_kind_map`'s label-anchored read) and `tests/test_relation_guards_14263.py` **7** (`s._get_proj().g.query(…)`), while `tortoise/relation_guards.py` scans as a file that carries NO statement — which is why the carrying-file move is `+1` and not `+2`) ⛔ **RE-MEASURED at THIS PR (#14415), at the MERGED tree** (the round-9 head: `origin/main` `b2d1e9086a` plus the peer lane's round-8/9 fixes): `--all-surface --json` reads **9,236 / 860 / 2,564** on the merged tree against **9,233 / 859 / 2,561** measured by running the same tool in a detached worktree AT `origin/main` `b2d1e9086a` — so the `+3` sites and `+1` carrying file are this branch's own round-9 test additions, a delta of two readings rather than an attribution file-by-file, and the `+3` scanned files are exactly this PR's own (`tortoise/batch_ingest.py`, `tests/test_14219_batch_ingest.py`, `tests/test_14219_batches_api.py`), none of which contributes a census-VISIBLE site (the thirteen statements `batch_ingest.py` really issues are behind a door predicate this census does not match — see this PR's cut paragraph in §7, and `#14422`). The pre-merge reading on this branch was **9,228 / 857 / 2,560** against main's **9,228 / 857 / 2,557** at `f7b3e9a5a77b`; main's own move from that base to the round-9 base (`b2d1e9086a`, **9,233 / 859 / 2,561**) is **+5 sites / +2 carrying files / +4 scanned files** and is main's, not this branch's (`#14625` review, P3 — the clause said `+2 / +2`, one main-move stale, and contradicted the two endpoints this cell publishes). ⛔ **RE-MEASURED AT THE MERGE WITH `origin/main` `29bb16b5b6b4` — this PR's conflict resolution, and the tree that ships: `--all-surface --json` reads 9,230 / 860 / 2,593** (sites / carrying files / scanned `.py`), against **9,236 / 860 / 2,564** at the round-9 head (`origin/main` `b2d1e9086a`, the last base this row was taken at). The two readings are stated as a delta and ⛔ NOT attributed file-by-file, and no sub-figure is carried forward from the older base: `main`'s `#14344` fold (PR #14597) landed in between and the pair moves in OPPOSITE directions — the scanned population grew by **29** `.py` files while `sites` fell by **6** — which is exactly why arithmetic on the markers cannot produce this row and the command is the only source (`uv run python tools/cypher_inventory.py --all-surface --json` at the head you are reading; `git ls-tree -r --name-only HEAD` **piped through** `grep -c '\.py$'` for the scanned-file count, which agrees with the tool's own — ⛔ the `.py` filter is part of that command and not decoration: the UNPIPED form lists every file type under the tree and is not a reading of this population at all, which is the same trap the re-cut below spells out for a `<sha>`-scoped `ls-tree`) ⛔ **RE-MEASURED ONE MORE TIME AT THE MERGE WITH `origin/main` `4b2fba3e8aa08` — PR #14625's rebase, and the tree that now ships: `--all-surface --json` reads 9,230 / 860 / 2,599** (sites / carrying files / scanned `.py`), against **9,230 / 860 / 2,593** at `29bb16b5b6b4`, the base this row was last taken at. `sites` and `files_with_sites` are **IDENTICAL** at both trees — which is what the six added `.py` files must do, since none of them carries a statement — and the `+6` scanned files are `main`'s `#14607` (PR #14617) plus its tests/tools growth; `git ls-tree -r --name-only HEAD \| grep -c '\.py$'` reads **2,599** and AGREES with the tool's own `files_scanned` here, so neither reading is an enumeration artefact ⛔ **RE-MEASURED AT THE REBASE ONTO `origin/main` `c1c8df1a3817` — and ⛔ THE TRIPLE IS THAT BASE TREE'S OWN READING, not the rebased head's: running `--all-surface --json` in an extracted tree at `c1c8df1a3817` (a `main` commit) reads 9,237 / 863 / 2,602** (sites / carrying files / scanned `.py`), against the 9,236 / 862 / 2,601 this row last read at `1aef0b618bcf`. The rebased head itself read 9,237 / 863 / **2,604** — this PR adds TWO scanned `.py` files (`tortoise/event_record.py`, `tests/test_13094_graphevent_record_home.py`) and neither carries a census-visible site, which is why `sites` and `files_with_sites` are IDENTICAL across that merge while the scanned column moves by two — stated as DERIVED from the base reading plus those two additions, because the rebase force-pushed over that head and no ref resolves it (the same reason the `#14858` clause above declines to name a sha it cannot read). The `+1 / +1 / +1` over `1aef0b618bcf` is `main`'s own growth between those two bases (the one added `.py` there, `tests/test_13450_ep_position_axis_participation.py`, carries a site, which is why `sites` and `files_with_sites` move WITH the scanned column). ⛔ An earlier cut of this clause printed the BASE's triple beside "this head" and cited `git diff --name-status origin/main`, a command with NO pathspec — it names every changed path of every type, and since it reads the MOVING `origin/main` that count only grows with every main landfall (⛔ which is why no number is typed here: an earlier cut typed one and it was stale within the hour) and cannot say anything about `.py` additions, let alone "seven `.py` paths, every one `M`"; the probe that answers the question is `git diff --name-status --diff-filter=A origin/main -- '*.py'`, which names exactly this PR's two files and no `main` addition. ⛔ **RE-MEASURED AT THE MERGE WITH `origin/main` `bbef0b88` — and ⛔ again THE TRIPLE IS THE BASE TREE'S OWN READING: `--all-surface --json` in an extracted tree at `bbef0b88` (a `main` commit) reads 9,237 / 863 / 2,603** (sites / carrying files / scanned `.py`), against **9,237 / 863 / 2,602** at `c1c8df1a3817`. The merged head at that cut read 9,237 / 863 / **2,605** — this PR's two scanned files on top of that base, neither carrying a site, so `sites` and `files_with_sites` are IDENTICAL and only the scanned column moves — stated as DERIVED, for the reason the clause above gives. The `+1` on that base is `main`'s `#14704` (`tests/test_14700_capture_in_flight_typed_refusal.py`), which carries no census-visible site — ATTRIBUTED, not assumed: `git diff --name-status --diff-filter=A c1c8df1a3817 bbef0b88 -- '*.py'` names exactly that one path (⛔ an earlier cut ran that probe against `HEAD` instead of `bbef0b88`, which made a `main` addition look like the merge's own). (`files_with_sites` moving WITH `sites` is what a `main` move that adds one carrying statement looks like — the distinction this row exists to preserve is that a `.py` file this PR merely EDITS cannot move either.) ⛔ **RE-MEASURED AT THE `#14858` REBASE, ONTO `origin/main` `9c18a0a475b7a` — which was this branch's merge base AT THAT REBASE: `--all-surface --json` reads 9,246 / 866 / 2,631** (sites / carrying files / scanned `.py`), against **9,237 / 863 / 2,627** measured by running the same verb in an extracted tree AT `9c18a0a475b7a` (`git ls-tree -r --name-only 9c18a0a475b7a \| grep -c '\.py$'` reads 2,627 and AGREES with the tool's own `files_scanned`). ⛔ **AT THE `#14858` REBASE'S HEAD the reading was `9,246 / 866 / 2,633`, measured there rather than carried:** `--all-surface --json` read `sites` **9,246** and `files_with_sites` **866** — the two did NOT move — while `files_scanned` read **2,633**, which `git ls-tree -r --name-only HEAD \| grep -c '\.py$'` independently reads and AGREES with. The two extra scanned files are `main`'s `tests/test_14860_non_ulid_id_two_stores.py` and `tests/test_14860_record_loss_vs_lag.py`, added by `1d1debcf7a` — now this branch's merge base, since this branch has merged it — and neither carries a site, which is why only the scanned column moved. ⛔ The **+9 sites / +3 carrying files / +4 scanned files** are THIS PR's — ENUMERATED per file with the tool's own parser rather than counted, because an enumeration that does not sum to the claimed delta is the defect an earlier cut of this cell shipped: `tests/_org_teardown.py` **+3**, `tests/test_14858_org_teardown.py` **+3**, `tortoise/hosted_api.py` **+2** (the membership seed and its rollback, the two `plain` WRITEs §7 attributes), `tests/test_14858_register_owner_delete.py` **+1** — summing to exactly **+9**, over the four new scanned `.py` files (`tests/_org_teardown.py`, `tests/test_14858_org_teardown.py`, `tests/test_14858_hosted_teardown.py`, `tests/test_14858_register_owner_delete.py`; the `hosted_teardown` one carries no site, which is why 3 files carry and 4 are scanned). ⛔ **An earlier cut of THIS sentence read 9,248 / 866 / 2,630 on this branch BEFORE the `30674016dfb7` rebase — TRUE at that head and FALSE here, and ⛔ NOT a `main` reading at all: `main` reads 9,239 / 863 / 2,627 at `30674016dfb7` and 9,237 / 863 / 2,627 at `0f1f13ac3b08d`.** ⚠️ That pre-rebase head is deliberately NOT named by a sha: the rebase force-pushed over it, so **no ref on `origin`** resolves it, and a sha a fresh clone cannot read is a figure nobody can re-derive. Its BASE is named instead — `3c95775d7e96`, an ancestor of `main` that reads 9,239 / 863 / 2,626 — so the triple stays measurable: 9,239 + the nine sites this PR adds = 9,248, 2,626 + the four `.py` files it adds = 2,630. The rot is the one the `⛔ RE-MEASURED … bbef0b88` clause above records: a figure beside a named base stops describing the shipped tree the moment the base moves. ⛔ **RE-MEASURED AT THIS CONFLICT RESOLUTION — the tree that ships: `--all-surface --json` reads 9,259 / 869 / 2,654** (sites / carrying files / scanned `.py`), against **9,246 / 866 / 2,633** at the `#14858` cut named above. The `+13 / +3 / +21` is stated as a delta of two readings and ⛔ NOT attributed file-by-file: `origin/main` moved from that cut's base (`9c18a0a475b7a`) to the merge base in between, and this branch adds its own two `adjacency` sites and one scanned module, so arithmetic on the markers cannot separate the two. ⚠️ **This row moved from an earlier reading of `9,260 / 868 / 2,636` at a previous conflict resolution**, which stopped being this head's figure once `origin/main` advanced past `f0753381ca09`'s predecessor — the same `bbef0b88` rot the clause above records, caught by the #14925 review. ⛔ **RE-MEASURED AGAIN at THIS conflict resolution (`origin/main` `75bcb97b1a` folded in, the tree that ships): 9,259 / 869 / 2,654.** `sites` and `files_with_sites` are **IDENTICAL** to the reading this row carried before the merge (`9,259 / 869 / 2,649`, MEASURED at that PR's pre-merge head — ⛔ NOT named by a sha, for this document's own reason: the rebase force-pushed over it and **no ref on `origin`** resolves it — `git ls-tree -r --name-only` at that tree \| `grep -c '\.py$'` reads 2,649, and an extracted `git archive` of that tree run through `--all-surface --json` reads the same triple, so the intermediate is a reading and not arithmetic: an earlier cut of this clause stated `2,648`, which is not the pre-merge head's count) — `sites` and `files_with_sites` being IDENTICAL across the merge is what the five scanned `.py` files `main` adds ON TOP OF that head must do, since none carries a census-visible site, and the merge's `+5` is `main`'s, ATTRIBUTED rather than assumed: `git diff --name-status --diff-filter=A f0753381ca09 75bcb97b1a -- '*.py'` names exactly six ADDED paths (`docs/evidence/14911-nand-audit/{classify_nand,enumerate_nand,sync_corpus_ground_truth}.py`, `eval/confidence-comparison/run.py`, `tests/test_record_verb.py`, `tortoise/confidence_comparison.py`), and ONE of them (`tests/test_record_verb.py`) had already landed on this branch before the merge — `git diff --name-status f0753381ca09 … --diff-filter=A -- '*.py'` — ⛔ with the second endpoint being this branch's own PRE-MERGE head, deliberately NOT named by a sha because a rebase force-pushed over it and no ref on `origin` resolves it — names THREE additions (`tortoise/event_record.py`, `tests/test_13094_graphevent_record_home.py`, and that same `tests/test_record_verb.py`), so the two attributions OVERLAP by one and cannot be added: from `f0753381ca09`'s 2,646, this branch's own TWO (`tortoise/event_record.py`, `tests/test_13094_graphevent_record_home.py`) plus the one `tests/test_record_verb.py` it shares with `main` reach the pre-merge 2,649, and `main`'s remaining FIVE reach the merged `2,654` (`2,646 + 2 + 6 = 2,654`, of which the branch owns two and `main` six). `git ls-tree -r --name-only HEAD tortoise \| grep '\.py$' \| grep -vc '^tortoise/test_'` reads **324** (this census's population, §0's row; ⛔ the `test_` exclusion is part of that command and not decoration — without it the same command reads **325**, because `tortoise/test_cross_ontology.py` is a top-level module the census's population excludes, and §7 prints the filtered form for that same reason) and `git ls-files \| grep -c '\.py$'` reads **2,654** — the tool's own `files_scanned` — so neither reading is an enumeration artefact. Measured with `uv run python tools/cypher_inventory.py --all-surface --json` at this head. ⛔ **RE-MEASURED AT THIS REBASE (`origin/main` `a42840581278f` folded in, the tree that ships and this branch's ACTUAL merge base): `--all-surface --json` reads 9,259 / 869 / 2,669** (sites / carrying files / scanned `.py`), against **9,259 / 869 / 2,657** measured by running the same verb in a detached worktree AT `origin/main` `a42840581278f`. `sites` and `files_with_sites` are **IDENTICAL** across the merge — what the twelve added `.py` files must do, since none of them carries a census-visible site — and the `+12` scanned files are this branch's OWN, ENUMERATED rather than counted: `tortoise/constraint_incompatibility.py`, `tortoise/declared_constraints.py`, `tortoise/declared_relations.py`, `tests/test_14924_nand_constraint.py`, and the eight `evals/` harness modules (`evals/business-mapping/{common,repeat,run_constraints,run_entities,run_relations,run_weaken,score}.py` and `evals/claim-relations/run.py`). `git ls-tree -r --name-only HEAD tortoise \| grep '\.py$' \| grep -vc '^tortoise/test_'` reads **327** (this census's population, §0's row) and `git ls-files \| grep -c '\.py$'` reads **2,669** — the tool's own `files_scanned` — so neither reading is an enumeration artefact. ⛔ **RE-MEASURED AT THE MERGE WITH `origin/main` `4dc313b5afd12` — the tree that ships: `--all-surface --json` reads 9,259 / 869 / 2,670** (sites / carrying files / scanned `.py`), against **9,259 / 869 / 2,658** measured by running the same verb in a detached worktree AT `4dc313b5afd12`. `sites` and `files_with_sites` are IDENTICAL across the merge — `main` added one scanned `.py` file that carries no census-visible site, and this branch's own twelve are already enumerated above — and `git ls-files \| grep -c '\.py$'` reads **2,670**, the tool's own `files_scanned`, so neither reading is an enumeration artefact. ⚠️ An earlier cut of THIS clause typed `2,667` beside `bcb3af52dfe36`, which was the reading at the PREVIOUS rebase target: `main` then added `tests/test_3713_one_capture_producer.py` and `tools/dedupe_session_events.py` (`#14986`), so the pair moved by two before this paragraph was written and the named base was no longer the merge base — the exact rot this row's own rule forbids, caught by `#14978`'s review rather than by a gate, because the row is unpinned. ⛔ **RE-MEASURED AT THIS REBASE — and unlike the clauses above, the BASE and the HEAD read the IDENTICAL triple: 9,288 / 877 / 2,684** (sites / carrying files / scanned `.py`). ⛔ THE TREE IS NAMED AT THIS HEAD, which is the rule this row exists to enforce and which the previous spelling of this sentence broke: `13f112fd6b36` was this branch's base when it was written, and `main` has since moved PAST it (`#15150` and the landfalls up to `e525e5995dd`), so that label now points one base behind the tree that ships (the reading there is 9,274 / 874 / 2,681, stated as history rather than as this head's). Measured the same way at the head's ACTUAL merge base — `uv run python tools/cypher_inventory.py --all-surface --json` in an extracted, `git add -A -f`-indexed tree at `e525e5995dd` — it reads exactly what the shipping head reads, which is what a branch that adds NO `.py` file must produce (`git diff --name-status --diff-filter=A origin/main..HEAD -- '*.py'` names nothing; this lane edits `tortoise/pipeline.py`, `pack_registry.py`, `status_folds.py` and `navigation.py` and adds no statement site). ⛔ The `+14 / +3 / +3` between this triple and the one at `13f112fd6b36` is `main`'s own movement across the eleven landfalls between those two bases (`git rev-list --count 13f112fd6b36..e525e5995dd` = 11, `#15066` through `#15135`), stated as a DELTA OF TWO READINGS and ⛔ NOT attributed file-by-file — `main` added three `.py` files in that span (`git diff --name-status --diff-filter=A 13f112fd6b36 e525e5995dd -- '*.py'`: `tests/test_10893_graph_lane_backlog_inside_wait_budget.py`, `tests/test_13989_eviction_arming.py`, `tools/projection_eviction_shadow.py`) while the SITE movement is not separable from the rest of its advance — and ⛔ NOT this branch's. ⛔ And the probe in the OLD spelling (`13f112fd6b36..HEAD`) named nothing only until `main` moved: it now names **THREE** ADDED paths — `tests/test_10893_graph_lane_backlog_inside_wait_budget.py`, `tests/test_13989_eviction_arming.py` and `tools/projection_eviction_shadow.py`, the same three the range probe above names — every one of them `main`'s own addition, which is why the `origin/main..HEAD` form is the one written above. |
=======
| product surface (this census) | **1336** | **104** | `tortoise/**/*.py`, test modules excluded |
| every tracked surface (`--all-surface`) | **9,300** | **878** | tests, `graph-scripts/`, `archive/`, `eval/`, `docs/`. ⛔ **RE-DERIVED at `a7baa98d05`'s OWN tree** — `--all-surface --json` reads **9,219 / 855 / 2,553** (sites / carrying files / scanned `.py`) when run on `a7baa98d05` itself (extracted with `git archive`, indexed, then run), and `git ls-tree -r --name-only a7baa98d05 \| grep -c '\.py$'` independently reads **2,553**. ⛔ **The merged-tree half is `9,228 / 857 / 2,555`, and it is taken at `b143bcacd1b6`** — `feat(14232): POST /v1/sessions ACKs inside the budget and extracts behind it`, landed as PR #14261 — and it CARRIES `a7baa98d05` and scans 2,555 `.py` (`git merge-base --is-ancestor a7baa98d05 b143bcacd1b6` → 0; `git ls-tree -r --name-only b143bcacd1b6 \| grep -c '\.py$'` → **2,555**). ⛔ A ref count was DELETED here (it read `325`): it is not a measurement but a read of the fleet's live ref population — measured **515 / 517 / 518** within one session — so it cannot be re-derived by a reader, and the `is-ancestor` probe above already carries the evidence it was offered for. Measured by extracting that tree (`git archive` + `git add -A -f`) and running `--all-surface --json` on it: **9,228 / 857 / 2,555**, against **9,219 / 855 / 2,553** on `a7baa98d05`'s own tree — so the delta is **+9 sites / +2 carrying files / +2 scanned files**. ⛔ **It is NOT a merge-parent reading, and that is why the narrower search that withdrew it was wrong**: the only two MERGES carrying that base and scanning 2,555 `.py` (`40bc2fde28a7` and its `merge(14038)` sibling — whose sha ⛔ is NOT named here, because it was force-pushed over and no ref on `origin` resolves it) read **9,220 / 856 / 2,555**, and the pair branch's own merge of that base (`a195295fe547`, `integration/pair-14140-14220` — ⛔ NOT `…-14232`, which is not a ref here) reads **9,219 / 855 / 2,556**. A search restricted to merges cannot see the squash commit they were integrating, so "no reachable tree reproduces it" was a claim wider than its evidence; the tree is NAMED here rather than inferred (`#14625` review, P1/P2). ⛔ **The triple it carried until now — `8,889 / 772 / 2,171` — was NOT that tree's reading**: `2,171` belongs to an older `main` (`a6c95425fba7` reads **2,173** `.py`), so the sha label had been re-pointed without re-measuring the reading and the `+339 / +85 / +384` it concluded measured no pair of trees at all (`#14625` review, P2). Every later re-cut in this cell names its own tree, which is why the reading to trust is the LAST one at the head you ship, not this one. ⛔ **OVERRIDES:** grading every stated figure in CI — the convergent default (extract the numeric claims, recompute them, fail the build when they drift; this document does exactly that for the 25 census pins) — this row is left UNPINNED on purpose, because its population includes `tests/` and a pin would red an unrelated PR for a number this document does not rest on. A dated measurement (at THIS merged head), NOT a pin, and deliberately so: this population includes `tests/`, so it moves on any test edit and a pin on it would red an unrelated PR for a number this document does not rest on (`#13098` review P2 — it has read 8,791 / 8,908 / 8,935 / 8,939 / 8,950 / 8,964 / 8,979 / 9,008 / 8,994 / 9,055 / 9,058 / 9,077 / 9,082 / 9,097 / 9,110 / 9,132 / 9,134 / 9,150 / 9,170 / 9,186 here, and only `9,208` reproduces at this tree — the **2,549** files it scans are `main`'s **2,547** at this merge (`0467ba329d7`) plus this PR's TWO added files (`tortoise/projection_worker.py`, `tests/test_14185_projection_worker.py`), neither of which carries a site, so `files_with_sites` is **854** at BOTH trees (re-measured after the merges of `2c0d66e2ec`, `69908d006b` and `1b0db0489408` — TWO of which grew it (`2c0d66e2ec` added 2 `.py` files, `1b0db0489408` added 2) and one of which added NONE (`69908d006b`'s `.py` diff is three modifications and no addition, so it grew nothing: an earlier cut of this row said so and that qualifier was lost in a re-cut, which is why it is restored here rather than dropped); the row read 2,539 before the last of those, which is why the figure is re-derived rather than carried) — `tests/` included, which is why these numbers move on a test edit. ⛔ RE-DERIVED, not carried: an earlier revision of this row stated 9,186 / 849 / 2,533 with `main` at 2,527, and all four were stale by the time the branch merged — measured with `uv run python tools/cypher_inventory.py --all-surface --json` at this head, which is the only thing that answers it (the pin cannot: this row is deliberately unpinned). That cut's delta was **+20 sites and +5 carrying files**, enumerated rather than counted, per file with the tool's own parser: `tortoise/outside_view.py` 3, `tortoise/resident_pin.py` 3, `tests/test_14012_outside_view.py` 9, `tests/test_14012_resident_pin.py` 3 and `tests/test_14012_resident_cli.py` 2 — the sixth added file, `tools/resident.py`, carries none. ⛔ RE-MEASURED AGAIN, and the previous cut of this very sentence is the proof the re-derivation rule is load-bearing: it read `+17` / `…outside_view.py` 8 / `+11 added files` — an enumeration summing to 19 beside a claimed delta of 17 — because the sites/files pair had been re-measured while the enumeration and the scanned-file count had not. Every figure here is now `--all-surface --json`'s own output at the head that ships, per file, and `git ls-tree`'s `.py` count for the file delta (⛔ the six files marked "this lane's" above were NOT this lane's: they went to `main` in `e74cf1d13d` (#14161), which took `main` from **2,535** at `dea00903b50f` to 2,541; the merge parent `b4da1f5c01` read **2,542**, `main` had moved to **2,547** by this re-cut's merge base `0467ba329d7`, and this branch adds exactly TWO scanned files — measured by `--all-surface` at each tree, not the eleven an earlier cut claimed). ⛔ **RE-MEASURED A FOURTH TIME at this re-cut's merge (`#14222`, merged with `origin/main` `0467ba329d7`)** — the base this merge actually took, and its merge-base with this head. The previous cut named `5e83c2a2f697`, which is now one base behind: `main` added **TWO** `.py` files between them (`git diff --name-status 5e83c2a2f697 0467ba329d7 --diff-filter=A -- '*.py'` → `tools/extractor_cost_measure.py`, `tests/test_extractor_cost_measure.py`), which is exactly why the scanned-file count moved **2,545**→**2,547** while `sites` **9,208** and `files_with_sites` **854** are unchanged — neither new file carries a statement, so it joins the scanned population without joining the carrying one. Every figure below was re-derived at the base that shipped. ⛔ **The Appendix was RED on the PREVIOUS base (`70fbd1a27dd5`) — and `main` had ALREADY repaired it before this merge, so the attribution matters.** The earlier cut of this sentence named `main` as the red one, and at the base this row now names (`0467ba329d7`) that is false: measured `70fbd1a2`'s committed table against `main`'s, **400** rows differ and **378** of them are `tortoise/sdk.py` (of **386** cited sdk.py rows) — that is `main` RE-CUTTING the staleness its own `sdk.py` growth had created, and `tortoise/sdk.py` reads 62,785 lines at BOTH trees, so the 62,764 → 62,785 growth that caused it predates both. At `0467ba329d7` `main`'s table is GREEN, because `main`'s own `--markdown` re-cut shipped with it: measured `main`'s table against this branch's table **at that cut** (`0467ba329d7`'s own head, not the head you are reading), **exactly ONE** row differed — the single `tortoise/monitoring.py` row for `_probe_once._run_query`, which sat at `:4823` on `main` and moved when this branch changed that file — so this merge's regeneration repairs that ONE row, not 378, and the earlier "**379**" figure (which counted the same row against the pre-re-cut base) does not describe this head. ⛔ `--check` stays GREEN over all of it, because the pins are scalars and an insertion is not a new statement. (An earlier cut of this row named `10e51693f1`: it is an ANCESTOR of that base, **twelve** commits behind it (`git rev-list --count 10e51693f1..0467ba329d7` = 12), and the figure DID move — it reads **2,545** scanned files (`git ls-tree -r --name-only 10e51693f1 \| grep -c '\.py$'`), not 2,547, because the two `extractor_cost_measure` files postdate it — but a reader who re-derives at the newer sha re-derives at the tree that shipped, which is the only base this rule accepts.): `main` alone reads **9,208 / 854 / 2,547** and the merged tree reads **9,208 / 854 / 2,549** — sites and carrying files IDENTICAL at both trees, which is what a module that issues no Cypher must do, and the two extra scanned files are this PR's own. The number beside this row names the tree it does — and at THIS row's tree, `38f2ab7fc594` merged into a branch that merges `#14263`'s relation-PAIR leg, `--all-surface --json` reads **9,219 / 855 / 2,551** against **9,211 / 854 / 2,549** measured by running the same tool in a detached worktree AT `38f2ab7fc594` (so neither figure is arithmetic on the other); the `+8` sites, `+1` carrying file and `+2` scanned files are this branch's own, enumerated per file by the tool's parser: `tortoise/sdk.py` **1** (`_endpoint_kind_map`'s label-anchored read) and `tests/test_relation_guards_14263.py` **7** (`s._get_proj().g.query(…)`), while `tortoise/relation_guards.py` scans as a file that carries NO statement — which is why the carrying-file move is `+1` and not `+2`) ⛔ **RE-MEASURED at THIS PR (#14415), at the MERGED tree** (the round-9 head: `origin/main` `b2d1e9086a` plus the peer lane's round-8/9 fixes): `--all-surface --json` reads **9,236 / 860 / 2,564** on the merged tree against **9,233 / 859 / 2,561** measured by running the same tool in a detached worktree AT `origin/main` `b2d1e9086a` — so the `+3` sites and `+1` carrying file are this branch's own round-9 test additions, a delta of two readings rather than an attribution file-by-file, and the `+3` scanned files are exactly this PR's own (`tortoise/batch_ingest.py`, `tests/test_14219_batch_ingest.py`, `tests/test_14219_batches_api.py`), none of which contributes a census-VISIBLE site (the thirteen statements `batch_ingest.py` really issues are behind a door predicate this census does not match — see this PR's cut paragraph in §7, and `#14422`). The pre-merge reading on this branch was **9,228 / 857 / 2,560** against main's **9,228 / 857 / 2,557** at `f7b3e9a5a77b`; main's own move from that base to the round-9 base (`b2d1e9086a`, **9,233 / 859 / 2,561**) is **+5 sites / +2 carrying files / +4 scanned files** and is main's, not this branch's (`#14625` review, P3 — the clause said `+2 / +2`, one main-move stale, and contradicted the two endpoints this cell publishes). ⛔ **RE-MEASURED AT THE MERGE WITH `origin/main` `29bb16b5b6b4` — this PR's conflict resolution, and the tree that ships: `--all-surface --json` reads 9,230 / 860 / 2,593** (sites / carrying files / scanned `.py`), against **9,236 / 860 / 2,564** at the round-9 head (`origin/main` `b2d1e9086a`, the last base this row was taken at). The two readings are stated as a delta and ⛔ NOT attributed file-by-file, and no sub-figure is carried forward from the older base: `main`'s `#14344` fold (PR #14597) landed in between and the pair moves in OPPOSITE directions — the scanned population grew by **29** `.py` files while `sites` fell by **6** — which is exactly why arithmetic on the markers cannot produce this row and the command is the only source (`uv run python tools/cypher_inventory.py --all-surface --json` at the head you are reading; `git ls-tree -r --name-only HEAD` **piped through** `grep -c '\.py$'` for the scanned-file count, which agrees with the tool's own — ⛔ the `.py` filter is part of that command and not decoration: the UNPIPED form lists every file type under the tree and is not a reading of this population at all, which is the same trap the re-cut below spells out for a `<sha>`-scoped `ls-tree`) ⛔ **RE-MEASURED ONE MORE TIME AT THE MERGE WITH `origin/main` `4b2fba3e8aa08` — PR #14625's rebase, and the tree that now ships: `--all-surface --json` reads 9,230 / 860 / 2,599** (sites / carrying files / scanned `.py`), against **9,230 / 860 / 2,593** at `29bb16b5b6b4`, the base this row was last taken at. `sites` and `files_with_sites` are **IDENTICAL** at both trees — which is what the six added `.py` files must do, since none of them carries a statement — and the `+6` scanned files are `main`'s `#14607` (PR #14617) plus its tests/tools growth; `git ls-tree -r --name-only HEAD \| grep -c '\.py$'` reads **2,599** and AGREES with the tool's own `files_scanned` here, so neither reading is an enumeration artefact ⛔ **RE-MEASURED AT THE REBASE ONTO `origin/main` `c1c8df1a3817` — and ⛔ THE TRIPLE IS THAT BASE TREE'S OWN READING, not the rebased head's: running `--all-surface --json` in an extracted tree at `c1c8df1a3817` (a `main` commit) reads 9,237 / 863 / 2,602** (sites / carrying files / scanned `.py`), against the 9,236 / 862 / 2,601 this row last read at `1aef0b618bcf`. The rebased head itself read 9,237 / 863 / **2,604** — this PR adds TWO scanned `.py` files (`tortoise/event_record.py`, `tests/test_13094_graphevent_record_home.py`) and neither carries a census-visible site, which is why `sites` and `files_with_sites` are IDENTICAL across that merge while the scanned column moves by two — stated as DERIVED from the base reading plus those two additions, because the rebase force-pushed over that head and no ref resolves it (the same reason the `#14858` clause above declines to name a sha it cannot read). The `+1 / +1 / +1` over `1aef0b618bcf` is `main`'s own growth between those two bases (the one added `.py` there, `tests/test_13450_ep_position_axis_participation.py`, carries a site, which is why `sites` and `files_with_sites` move WITH the scanned column). ⛔ An earlier cut of this clause printed the BASE's triple beside "this head" and cited `git diff --name-status origin/main`, a command with NO pathspec — it names every changed path of every type, and since it reads the MOVING `origin/main` that count only grows with every main landfall (⛔ which is why no number is typed here: an earlier cut typed one and it was stale within the hour) and cannot say anything about `.py` additions, let alone "seven `.py` paths, every one `M`"; the probe that answers the question is `git diff --name-status --diff-filter=A origin/main -- '*.py'`, which names exactly this PR's two files and no `main` addition. ⛔ **RE-MEASURED AT THE MERGE WITH `origin/main` `bbef0b88` — and ⛔ again THE TRIPLE IS THE BASE TREE'S OWN READING: `--all-surface --json` in an extracted tree at `bbef0b88` (a `main` commit) reads 9,237 / 863 / 2,603** (sites / carrying files / scanned `.py`), against **9,237 / 863 / 2,602** at `c1c8df1a3817`. The merged head at that cut read 9,237 / 863 / **2,605** — this PR's two scanned files on top of that base, neither carrying a site, so `sites` and `files_with_sites` are IDENTICAL and only the scanned column moves — stated as DERIVED, for the reason the clause above gives. The `+1` on that base is `main`'s `#14704` (`tests/test_14700_capture_in_flight_typed_refusal.py`), which carries no census-visible site — ATTRIBUTED, not assumed: `git diff --name-status --diff-filter=A c1c8df1a3817 bbef0b88 -- '*.py'` names exactly that one path (⛔ an earlier cut ran that probe against `HEAD` instead of `bbef0b88`, which made a `main` addition look like the merge's own). (`files_with_sites` moving WITH `sites` is what a `main` move that adds one carrying statement looks like — the distinction this row exists to preserve is that a `.py` file this PR merely EDITS cannot move either.) ⛔ **RE-MEASURED AT THE `#14858` REBASE, ONTO `origin/main` `9c18a0a475b7a` — which was this branch's merge base AT THAT REBASE: `--all-surface --json` reads 9,246 / 866 / 2,631** (sites / carrying files / scanned `.py`), against **9,237 / 863 / 2,627** measured by running the same verb in an extracted tree AT `9c18a0a475b7a` (`git ls-tree -r --name-only 9c18a0a475b7a \| grep -c '\.py$'` reads 2,627 and AGREES with the tool's own `files_scanned`). ⛔ **AT THE `#14858` REBASE'S HEAD the reading was `9,246 / 866 / 2,633`, measured there rather than carried:** `--all-surface --json` read `sites` **9,246** and `files_with_sites` **866** — the two did NOT move — while `files_scanned` read **2,633**, which `git ls-tree -r --name-only HEAD \| grep -c '\.py$'` independently reads and AGREES with. The two extra scanned files are `main`'s `tests/test_14860_non_ulid_id_two_stores.py` and `tests/test_14860_record_loss_vs_lag.py`, added by `1d1debcf7a` — now this branch's merge base, since this branch has merged it — and neither carries a site, which is why only the scanned column moved. ⛔ The **+9 sites / +3 carrying files / +4 scanned files** are THIS PR's — ENUMERATED per file with the tool's own parser rather than counted, because an enumeration that does not sum to the claimed delta is the defect an earlier cut of this cell shipped: `tests/_org_teardown.py` **+3**, `tests/test_14858_org_teardown.py` **+3**, `tortoise/hosted_api.py` **+2** (the membership seed and its rollback, the two `plain` WRITEs §7 attributes), `tests/test_14858_register_owner_delete.py` **+1** — summing to exactly **+9**, over the four new scanned `.py` files (`tests/_org_teardown.py`, `tests/test_14858_org_teardown.py`, `tests/test_14858_hosted_teardown.py`, `tests/test_14858_register_owner_delete.py`; the `hosted_teardown` one carries no site, which is why 3 files carry and 4 are scanned). ⛔ **An earlier cut of THIS sentence read 9,248 / 866 / 2,630 on this branch BEFORE the `30674016dfb7` rebase — TRUE at that head and FALSE here, and ⛔ NOT a `main` reading at all: `main` reads 9,239 / 863 / 2,627 at `30674016dfb7` and 9,237 / 863 / 2,627 at `0f1f13ac3b08d`.** ⚠️ That pre-rebase head is deliberately NOT named by a sha: the rebase force-pushed over it, so **no ref on `origin`** resolves it, and a sha a fresh clone cannot read is a figure nobody can re-derive. Its BASE is named instead — `3c95775d7e96`, an ancestor of `main` that reads 9,239 / 863 / 2,626 — so the triple stays measurable: 9,239 + the nine sites this PR adds = 9,248, 2,626 + the four `.py` files it adds = 2,630. The rot is the one the `⛔ RE-MEASURED … bbef0b88` clause above records: a figure beside a named base stops describing the shipped tree the moment the base moves. ⛔ **RE-MEASURED AT THIS CONFLICT RESOLUTION — the tree that ships: `--all-surface --json` reads 9,259 / 869 / 2,654** (sites / carrying files / scanned `.py`), against **9,246 / 866 / 2,633** at the `#14858` cut named above. The `+13 / +3 / +21` is stated as a delta of two readings and ⛔ NOT attributed file-by-file: `origin/main` moved from that cut's base (`9c18a0a475b7a`) to the merge base in between, and this branch adds its own two `adjacency` sites and one scanned module, so arithmetic on the markers cannot separate the two. ⚠️ **This row moved from an earlier reading of `9,260 / 868 / 2,636` at a previous conflict resolution**, which stopped being this head's figure once `origin/main` advanced past `f0753381ca09`'s predecessor — the same `bbef0b88` rot the clause above records, caught by the #14925 review. ⛔ **RE-MEASURED AGAIN at THIS conflict resolution (`origin/main` `75bcb97b1a` folded in, the tree that ships): 9,259 / 869 / 2,654.** `sites` and `files_with_sites` are **IDENTICAL** to the reading this row carried before the merge (`9,259 / 869 / 2,649`, MEASURED at that PR's pre-merge head — ⛔ NOT named by a sha, for this document's own reason: the rebase force-pushed over it and **no ref on `origin`** resolves it — `git ls-tree -r --name-only` at that tree \| `grep -c '\.py$'` reads 2,649, and an extracted `git archive` of that tree run through `--all-surface --json` reads the same triple, so the intermediate is a reading and not arithmetic: an earlier cut of this clause stated `2,648`, which is not the pre-merge head's count) — `sites` and `files_with_sites` being IDENTICAL across the merge is what the five scanned `.py` files `main` adds ON TOP OF that head must do, since none carries a census-visible site, and the merge's `+5` is `main`'s, ATTRIBUTED rather than assumed: `git diff --name-status --diff-filter=A f0753381ca09 75bcb97b1a -- '*.py'` names exactly six ADDED paths (`docs/evidence/14911-nand-audit/{classify_nand,enumerate_nand,sync_corpus_ground_truth}.py`, `eval/confidence-comparison/run.py`, `tests/test_record_verb.py`, `tortoise/confidence_comparison.py`), and ONE of them (`tests/test_record_verb.py`) had already landed on this branch before the merge — `git diff --name-status f0753381ca09 … --diff-filter=A -- '*.py'` — ⛔ with the second endpoint being this branch's own PRE-MERGE head, deliberately NOT named by a sha because a rebase force-pushed over it and no ref on `origin` resolves it — names THREE additions (`tortoise/event_record.py`, `tests/test_13094_graphevent_record_home.py`, and that same `tests/test_record_verb.py`), so the two attributions OVERLAP by one and cannot be added: from `f0753381ca09`'s 2,646, this branch's own TWO (`tortoise/event_record.py`, `tests/test_13094_graphevent_record_home.py`) plus the one `tests/test_record_verb.py` it shares with `main` reach the pre-merge 2,649, and `main`'s remaining FIVE reach the merged `2,654` (`2,646 + 2 + 6 = 2,654`, of which the branch owns two and `main` six). `git ls-tree -r --name-only HEAD tortoise \| grep '\.py$' \| grep -vc '^tortoise/test_'` reads **324** (this census's population, §0's row; ⛔ the `test_` exclusion is part of that command and not decoration — without it the same command reads **325**, because `tortoise/test_cross_ontology.py` is a top-level module the census's population excludes, and §7 prints the filtered form for that same reason) and `git ls-files \| grep -c '\.py$'` reads **2,654** — the tool's own `files_scanned` — so neither reading is an enumeration artefact. Measured with `uv run python tools/cypher_inventory.py --all-surface --json` at this head. ⛔ **RE-MEASURED AT THIS REBASE (`origin/main` `a42840581278f` folded in, the tree that ships and this branch's ACTUAL merge base): `--all-surface --json` reads 9,259 / 869 / 2,669** (sites / carrying files / scanned `.py`), against **9,259 / 869 / 2,657** measured by running the same verb in a detached worktree AT `origin/main` `a42840581278f`. `sites` and `files_with_sites` are **IDENTICAL** across the merge — what the twelve added `.py` files must do, since none of them carries a census-visible site — and the `+12` scanned files are this branch's OWN, ENUMERATED rather than counted: `tortoise/constraint_incompatibility.py`, `tortoise/declared_constraints.py`, `tortoise/declared_relations.py`, `tests/test_14924_nand_constraint.py`, and the eight `evals/` harness modules (`evals/business-mapping/{common,repeat,run_constraints,run_entities,run_relations,run_weaken,score}.py` and `evals/claim-relations/run.py`). `git ls-tree -r --name-only HEAD tortoise \| grep '\.py$' \| grep -vc '^tortoise/test_'` reads **327** (this census's population, §0's row) and `git ls-files \| grep -c '\.py$'` reads **2,669** — the tool's own `files_scanned` — so neither reading is an enumeration artefact. ⛔ **RE-MEASURED AT THE MERGE WITH `origin/main` `4dc313b5afd12` — the tree that ships: `--all-surface --json` reads 9,259 / 869 / 2,670** (sites / carrying files / scanned `.py`), against **9,259 / 869 / 2,658** measured by running the same verb in a detached worktree AT `4dc313b5afd12`. `sites` and `files_with_sites` are IDENTICAL across the merge — `main` added one scanned `.py` file that carries no census-visible site, and this branch's own twelve are already enumerated above — and `git ls-files \| grep -c '\.py$'` reads **2,670**, the tool's own `files_scanned`, so neither reading is an enumeration artefact. ⚠️ An earlier cut of THIS clause typed `2,667` beside `bcb3af52dfe36`, which was the reading at the PREVIOUS rebase target: `main` then added `tests/test_3713_one_capture_producer.py` and `tools/dedupe_session_events.py` (`#14986`), so the pair moved by two before this paragraph was written and the named base was no longer the merge base — the exact rot this row's own rule forbids, caught by `#14978`'s review rather than by a gate, because the row is unpinned. ⛔ **RE-MEASURED AT THIS REBASE — and unlike the clauses above, the BASE and the HEAD read the IDENTICAL triple: 9,288 / 877 / 2,684** (sites / carrying files / scanned `.py`). ⛔ THE TREE IS NAMED AT THIS HEAD, which is the rule this row exists to enforce and which the previous spelling of this sentence broke: `13f112fd6b36` was this branch's base when it was written, and `main` has since moved PAST it (`#15150` and the landfalls up to `e525e5995dd`), so that label now points one base behind the tree that ships (the reading there is 9,274 / 874 / 2,681, stated as history rather than as this head's). Measured the same way at the head's ACTUAL merge base — `uv run python tools/cypher_inventory.py --all-surface --json` in an extracted, `git add -A -f`-indexed tree at `e525e5995dd` — it reads exactly what the shipping head reads, which is what a branch that adds NO `.py` file must produce (`git diff --name-status --diff-filter=A origin/main..HEAD -- '*.py'` names nothing; this lane edits `tortoise/pipeline.py`, `pack_registry.py`, `status_folds.py` and `navigation.py` and adds no statement site). ⛔ The `+14 / +3 / +3` between this triple and the one at `13f112fd6b36` is `main`'s own movement across the eleven landfalls between those two bases (`git rev-list --count 13f112fd6b36..e525e5995dd` = 11, `#15066` through `#15135`), stated as a DELTA OF TWO READINGS and ⛔ NOT attributed file-by-file — `main` added three `.py` files in that span (`git diff --name-status --diff-filter=A 13f112fd6b36 e525e5995dd -- '*.py'`: `tests/test_10893_graph_lane_backlog_inside_wait_budget.py`, `tests/test_13989_eviction_arming.py`, `tools/projection_eviction_shadow.py`) while the SITE movement is not separable from the rest of its advance — and ⛔ NOT this branch's. ⛔ And the probe in the OLD spelling (`13f112fd6b36..HEAD`) named nothing only until `main` moved: it now names **EIGHT** ADDED paths at this head — the THREE the fixed range above names (`tests/test_10893_graph_lane_backlog_inside_wait_budget.py`, `tests/test_13989_eviction_arming.py`, `tools/projection_eviction_shadow.py`) **plus** the FIVE `main` added between that range's end (`e525e5995dd`) and this head (`docs/evidence/14853-object-carrier/probe.py`, `tests/test_10893_last_used_not_in_the_path.py`, `tests/test_15147_ep_scenario.py`, `tests/test_15170_record_tenant_count.py`, `tools/record_tenant_count.py`), the same five the `+5` clause below counts — every one of them `main`'s own addition,  ⛔ **RE-MEASURED AT THIS MERGE (`origin/main` `2b5c77c247` folded in — the tree that ships): `--all-surface --json` reads 9,300 / 878 / 2,689** (sites / carrying files / scanned `.py`), against **9,288 / 877 / 2,684** at `e525e5995dd`. `sites` moved +12 and `files_with_sites` +1 because `main` MOVED census-visible sites in that span — ⛔ and "landed census-bearing `.py` files" alone does NOT sum to it: `main` also EDITED files already on the tree, and those edits carry sites too (`tests/test_sdk.py`, `tortoise/sdk.py` and `tests/test_decide.py` all move between these two bases — 309 insertions across the three — while this branch changes none of them), so this row's own enumeration of the five landed `.py` files is NOT a per-site account of the `+12`. Stated as a DELTA OF TWO READINGS and ⛔ NOT attributed file-by-file, for the reason every clause above gives. The `+5` scanned files are this merge’s own (five `.py` files `main` added between those two bases), and `git ls-tree -r --name-only HEAD \| grep -c '\.py$'` reads 2,689 and AGREES with the tool’s own `files_scanned`, so this is not an enumeration artefact. `--check` stays GREEN over the move — these are the unpinned row’s figures, and the 25 pins are scalars over the `tortoise/` population, which this merge does not change, which is why the `origin/main..HEAD` form is the one written above. |
>>>>>>> origin/main

3,015 sits between them, so it is not a rounding error on either population — it has no predicate
here. **This document therefore does not adopt it, and does not reconcile TO it.** It replaces it
with a count that is regenerated and *pinned* (§7), so the next lane does not have to guess which of
five numbers is the surface.

### The census method, in one paragraph

`tools/cypher_inventory.py` walks `git ls-files` (the index — never a recursive walk), parses each
file's AST, and finds every call to a query door (`query` / `ro_query` / `execute`). The statement
text is resolved statically through module and function constants, `+`-concatenation, `%`-formatting
and f-strings; an interpolation or a local binding it cannot fold is kept as `{}` / `???` and the
site is marked **partial** — never dropped. A door call whose text resolves to nothing is counted as
**unresolved** (the over-report polarity `#9124` established: "not provably read-only is write"
becomes here "not provably resolvable is unresolved"). Door calls whose statement is not Cypher at
all — a Postgres `execute`, a driver call — are counted as **non-Cypher** and excluded from every
shape total, so a total cannot be inflated by them.

### The reconciliation, measured (not inferred)

The predicates, stated exactly as `rg_totals` runs them — a shell `rg` reproduces NEITHER number, for
two reasons given below the block, so the block does not pretend it does:

```text
population: every tracked `tortoise/**/*.py` except `tortoise/test_*.py`
            (the 329 files the tool reports as `py_files`), scanned as WHOLE TEXT

door predicate   : re.compile(r"\.(?:ro_)?(?:query|execute)\s*\()")
verb predicate   : re.compile(r"\b(?:MATCH|MERGE)\s*\(", re.IGNORECASE)

<<<<<<< HEAD
1,667 occurrences of the door predicate across 116 files
2,471 occurrences of the verb predicate across 157 files   (upper-bound shape, see below)
=======
1,666 occurrences of the door predicate across 115 files
2,470 occurrences of the verb predicate across 156 files   (upper-bound shape, see below)
>>>>>>> origin/main

1,667  regex door-pattern occurrences
  −55  occurrences on a line carrying NO door call (comments and docstrings)
= 1,612  occurrences on a line carrying a door CALL          [measured]
  − 0   of those, the AST did not record (residual)
<<<<<<< HEAD
= 1,612  AST door calls
= 1337  classified Cypher statements + 275 non-Cypher door calls
=======
= 1,611  AST door calls
= 1,336  classified Cypher statements + 275 non-Cypher door calls
>>>>>>> origin/main
```

⛔ **The predicates, stated exactly as `rg_totals` runs them — and where a shell `rg` diverges.**
The population is every TRACKED `tortoise/**/*.py` except `tortoise/test_*.py` (329 files; the tool
prints it as `py_files`), scanned as WHOLE TEXT — so `\s` spans a newline, which a line-based `rg`
cannot do. Measured on this tree:

<<<<<<< HEAD
* `rg -o '\.(ro_)?(query|execute)\s*\(' <those 329 files>` → **1,667** across **116** files: exactly the
tool's number. A bare `rg … tortoise/` gives **1,673 / 117**, the 6 extra occurrences living in
the one `tortoise/test_*.py` that exists; `--glob '!tortoise/test_*.py'` reproduces **1,667 / 116** on
this tree, because
every excluded test module here is TOP LEVEL, so the glob's scope and `TEST_MODULE`'s scope coincide
— they would diverge if a nested `tortoise/**/test_*.py` ever appeared.
* `rg -io '\b(MATCH|MERGE)\s*\(' <those 329 files>` → **2,457** across **156** files, while the tool
reports 2,471 / 157. The 14-occurrence, one-file gap is the WHOLE-TEXT class — and ⚠️ it is **not**
=======
* `rg -o '\.(ro_)?(query|execute)\s*\(' <those 328 files>` → **1,666** across **115** files: exactly the
tool's number. A bare `rg … tortoise/` gives **1,672 / 116**, the 6 extra occurrences living in
the one `tortoise/test_*.py` that exists; `--glob '!tortoise/test_*.py'` reproduces **1,666 / 115** on
this tree, because
every excluded test module here is TOP LEVEL, so the glob's scope and `TEST_MODULE`'s scope coincide
— they would diverge if a nested `tortoise/**/test_*.py` ever appeared.
* `rg -io '\b(MATCH|MERGE)\s*\(' <those 328 files>` → **2,456** across **155** files, while the tool
reports 2,470 / 156. The 14-occurrence, one-file gap is the WHOLE-TEXT class — and ⚠️ it is **not**
>>>>>>> origin/main
string concatenation, which this paragraph claimed until now: all 14 CROSS-LINE matches (a line that
ends on the verb whose next line opens the parenthesis) are a comment, docstring or wrapped Cypher
example — **eleven** are wrapped English sentences / docstring prose (e.g. `oauth.py`'s “limits match” /
“(#329): preserve None”, and `record_projection.py`'s “an INLINE property MATCH / (`(s:Session
{id:$sid})`)”, whose parenthesis OPENS a parenthetical rather than continuing a statement) and
**three** are wrapped Cypher EXAMPLES (`projection/__init__.py`, `record_projection.py`,
`vector_write.py`), where the predicate's `(` is the next clause of the SAME statement. Enumerated,
not inferred — and ⛔ **BY COMMAND, never by
citing `file:line` in this paragraph**: a line number written here rots on the next main-move (this
sentence carried one that a merge shifted, and a reader sent to it finds prose with no `MATCH (` in
it). Re-enumerate at your head by keeping only whole-text matches whose span contains a newline. That
predicate over the same 329 files finds exactly 14 — the verb-at-end-of-line scan alone finds **192**,
and the number is not a second version of the 14: **14** of those lines are the cross-line matches just
enumerated, and the other **178** are a COMMENT or docstring line that simply ENDS on the word (“any
failure on the read/parse/merge”, “first match”, “the old name-keyed MERGE”, `projection/__init__.py`'s
“(#13330 post-merge” that `#13399` added, …) with nothing following, which the case-insensitive
predicate counts and which is why the predicate has to be stated — `tortoise/ended.py` carries none of
them, so the count does not ride on that file — and none of the 14 is an executable Cypher literal
split by implicit
concatenation (`"… MATCH " "("` occurs nowhere in this tree): the break is prose or a wrapped Cypher
example INSIDE a docstring, which is why the tool's verb total is an upper bound. ⛔ **THE THIRTY-THREE
OCCURRENCES `tortoise/constraint_incompatibility.py` CARRIES AT THIS HEAD ARE PYTHON `.match(` CALLS
AND TWO COMMENT LINES, NOT CYPHER** (re-enumerated here rather than carried: `grep -oiE
'\b(MATCH|MERGE)\s*\('` on that module reads **33** = **31** lowercase `.match(` calls plus the
wrapped `match (` of one comment and the uppercase `MATCH (` of another, the last being the ONLY
case-SENSITIVE hit) — `_THOUSANDS.match(`, `_DECIMAL_COMMA.match(`, `_RANGE_AFTER.match(`,
`_CAP_CONTINUATION.match(`, `_BOUND_TRAILING.match(`, `_FINE_PERIOD.match(`, `_YEAR_TOKEN.match(`
and bare `re.match(` calls — all of which the case-INSENSITIVE predicate reads as verbs and the AST
never sees, which is why `sites` does not move for them (the exact per-name multiplicity is NOT
restated here: it moved once already, and `grep -oiE '\b(MATCH|MERGE)\s*\('` on the module is the
reading). They are
a new instance of the upper-bound class this paragraph exists to name, enumerated by
`rg -in '\b(MATCH|MERGE)\s*\('` on that one module.
(A bare case-sensitive `rg` gives **2,148**, and `-i` without the exclusion **2,552** — ⛔ both over
`tortoise/` with **no type filter**, which is not the population this row is about and is why the
number beside it was un-reproducible before `#13098`'s review asked for the predicate. Over the 328
`.py` files the same two predicates read **2,145** and **2,456**; with `-t py` and the test-module
exclusion dropped they read **2,147** and **2,459**. The 93-occurrence 2,459→2,552 gap is entirely
`*.ts` / `*.mjs` / `*.sh` — enumerated, it is `tortoise/pi-hooks/tortoise-volunteer.test.ts` 50,
`tortoise/pi-hooks/tortoise-capture.test.ts` 37, `tortoise/pi-hooks/store-sync.test.mjs` 3,
`tortoise/pi-hooks/tortoise-capture.ts` 1, `tortoise/openclaw-plugin/index.test.mjs` 1,
`tortoise/claude-hooks/volunteer-turn.sh` 1 — so a bare `rg -o` that reads as one number is THREE, and the population decides which.)
⛔ **RE-DERIVED at this commit's own tree (main `0802c9836a`) rather than carried, and RE-VERIFIED at the rebase onto `e525e5995dd` where every figure in this paragraph reproduces EXACTLY (2,463 / 2,449 / 2,141 / 2,545 / 2,138 / 2,140 / 2,452 — re-run at that tree, not carried):** every verb figure in the two paragraphs above was **5 lower** in the spelling this commit replaces — the deck read 2,458, `rg -io` 2,444, the no-type-filter pair 2,136 / 2,540, the `.py`-population pair 2,133 / 2,444, and the `-t py` pair 2,135 / 2,447 — and those are on this commit's own `-` lines, so the history is re-derivable rather than asserted. No pin could catch the move, because the verb total is not one of the 25. Each figure above is `rg`'s or the tool's own output at THIS tree, re-measured here rather than carried from the earlier `#13094` re-cut, and the next lane re-runs the commands above rather than quoting these. The 14-occurrence whole-text gap and the 93-occurrence non-`.py` gap are UNCHANGED by the re-cut (2,463 − 2,449 = 14; 2,545 − 2,452 = 93), which is the check that this was a re-measurement and not an arithmetic carry.

The first three rows of the block are measured by the tool (`--json` → `rg_totals`); the **−55** and
the **= 1,611 on a door-call line** are both counts, not differences.⛔ The **residual** row is
the only derived one — it is the gap between the regex's own line-based count and the AST's node
count, printed so a reader can see the arithmetic close, and a NON-zero there is the signal that the
two measurements have stopped agreeing. It is also the value the first version of this tool silently
absorbed: the review caught that version closing over a 52-statement undercount. The row is now
falsifiable rather than decorative — `rg_totals` carries `lines_where_regex_and_ast_disagree`, a
PER-LINE cross-check the totals structurally cannot express (a balanced pair of opposite errors
leaves every total above closing perfectly), pinned at 0 by the census suite. An earlier revision of
this paragraph called the residual "a measurement, not a convenience", which reversed the row it
names (`#13098` review P3). The
`MATCH|MERGE` figure is **not** a statement count and is printed only because a reader will run it:
one statement can contain two node patterns, and a statement built with `UNWIND` contains none, so it
is an upper-bound shape, never a census.

---

## 2. The shape, and the verdict that follows from it

Shape is decided by **what the statement needs**, in this precedence (first match wins — the order is
the point, because a statement that needs a walk also matches "plain"):

| shape | test | needs | verdict |
|---|---|---|---|
| `ddl` | `CREATE/DROP INDEX\|CONSTRAINT`, `CALL db.indexes` | graph maintenance | **stays** |
| `fulltext` | `db.idx.fulltext.*` | the in-graph text index | **stays** — `SEARCH-ARCHITECTURE.md` §6.2; `#13099` measured the gate and the decision stands |
| `vector` | `db.idx.vector.*` | ANN over embeddings | **moved** — §3's one decided move (`#11642`); a leftover is an exception |
| `traversal` | `-[…*…]-`, `shortestPath` | a variable-length walk | **stays** — §3 |
| `adjacency` | an edge pattern, fixed length | pattern match over adjacency | **measure** — `#13098` calls it "case by case"; `#13083` owns placement |
| `ep` | `ep_*`, `posterior_*`, `baseline_*`, `confidence` | EP state (arithmetic in Python) | **stays** — §6.3's carve-out |
| `plain` | none of the above | nothing graph-shaped | **candidate** (read) / **stays** (write) |

⛔ **`ddl` is FIRST, and the order matters as much as the tests.** A statement that CREATES a
fulltext or vector index names one (`CALL db.idx.fulltext.createNodeIndex(…)`), so the DDL arm has to
claim it before the text-index arms see the name; a `queryNodes` QUERY matches no DDL arm and falls
through to `fulltext`. This table previously listed `fulltext`/`vector` ahead of `ddl`, which was the
reverse of `classify()` and of what `test_shape_precedence` pins — a doc that named the wrong
precedence while the code did the right thing (`#13098` review F4).

**Role** separates a read from a write, because the verdict is shape × role. A `plain` **write**
maintains the derived copy: it stays until `#13083` makes that shape `record_only`, at which point the
write disappears with the node it maintained — moving it to SQL is not the same operation.

**Role is decided by the presence of a write clause ANYWHERE in the statement**, not by a line-start
keyword: `WRITE_VERB` handles the leading form and `WRITE_INLINE` the inline one, and the inline arm
covers every spelling a real statement uses — `SET n.x = …`, `SET n += …`, `SET n = …`, `SET n:Label`,
the folded `SET {}` / `SET ???` that a concatenated literal leaves behind, and an inline
`MERGE (…)` / `CREATE (…)` / `DELETE` / `REMOVE` / `DETACH DELETE`. ⛔ The first version of that arm
matched only the dotted form, so `MATCH (n:Point {id:$id}) SET n += $props` and every inline `MERGE`
read as a **read** — i.e. a graph write published as a migration candidate, the one direction the
verdict flips. It inflated this table's `plain` read count by 20 and the `adjacency` read count by 68
(`#13098` review P2; `test_an_inline_write_clause_is_a_write_not_a_candidate` pins each spelling, and
`test_a_read_clause_is_still_a_read` pins that the widened arm does not swallow plain reads).

**The verdict function cites §3 and §6.2/§6.3 rather than re-deciding them.** Nothing in this
inventory proposes moving a shape the recorded decision keeps. Where the inventory *suggests*
something §3 keeps could leave (`adjacency`), the verdict is `measure`, and the route is `#13083`'s
placement table — or, for a shape §3 names explicitly, a reopen argued on `#4051`. Not this doc.

---

## 3. Counts by shape × role

| shape | total | roles |
|---|---|---|
| `plain` | **886** | read=599, write=287 |
| `adjacency` | **294** | read=193, write=101 |
| `ep` | **32** | read=21, write=11 |
| `ddl` | **17** | ddl=17 |
| `traversal` | **3** | read=3 |
| `fulltext` | **2** | read=2 |
| `unresolved` | **103** | unresolved=103 |

⛔ **RE-CUT AT THIS HEAD, because the row had drifted TWICE: it read `875` / `read=589`
at an earlier base (a table summing to 1,327 against that base's `sites` pin of `1,332`),
and it then still read `882` / `read=595` with `unresolved` **105** while §0, the 25
anchors and this branch's own narrative had already been re-cut to `884` / `597` / `103`
by `#15117`'s two re-classifications, which this branch carries. Every row above is now
the tool's own `shape_matrix` at this tree (`--json`), and the same reading the 25 pins
carry: `plain` **886** (`read` **599** + `write` **287**), `adjacency` **294** (193/101),
`ep` **32** (21/11), `ddl` **17**, `traversal` **3**, `fulltext` **2**, `unresolved`
**103** — which sums to **1,337** = `sites`, as a shape table must. ⛔ THE `884` / `597` /
`1,335` THIS PARAGRAPH USED TO CARRY HERE WERE THAT EARLIER BASE'S, and the re-cut that
moved the table and the anchors to `885` / `598` / `1,336` (`main`'s `#15158`, one added
classified site) left this sentence behind — a page whose table said 885 beside a
narrative that said 884, with `--check` GREEN over both because it grades the anchors and
nothing else (the `#14624` class this document names for itself). ⛔ Re-derive these
figures by RUNNING `tools/cypher_inventory.py --check` at the head you are reading, never
by trusting this sentence. The `partial` count
in the prose below is re-cut with it (`327` → **330**), because it is the same run's
`partial` and that re-classification is what moved it. ⛔ The figures an EARLIER re-cut of
this paragraph recorded belong to THAT base and stay as history: `partial` `321` → **324**,
§1's population line `317` → **318** (the tool's own `py_files`), and §4's two `589`
references → **594** at that re-cut and → **598** at this head (the walk's own cut moved
them once more — the `candidate:SQL-shaped` verdict). Every one of them is a PREVIOUS-base
figure that no pin covers, because the pins are scalars in §0 rather than the prose that
explains them: `--check` printed `25 pinned counts match` while §3 published all of them
stale, so a reader who trusts the green alone is reading the older tree (#14625 review,
the `#14624` class).

**What the unresolved bucket is.** 103 sites hand a door a statement built where no static reader
can follow: a **parameter** (`def _count(proj, query: str)` in `tortoise/audit.py:252`), a
**call-built** string (`proj.g.query(cypher, …)` where `cypher` is an argument), a helper's return
value, or — since `#13098` review P1 — a `CALL` whose procedure NAME the text cannot prove
(`CALL {}('Point')` where the name was folded out of a loop variable, and `CALL apoc.…` where
read-vs-write is the plugin's business). The last arm exists because two of these WERE published as
migration candidates: `tortoise/projection/__init__.py` loops over `("db.idx.fulltext.drop",
"db.idx.fulltext.dropIndex")`, the resolver folded the name, and a fulltext-index DROP was counted
as a `plain` READ — the one direction a verdict flips. Both of its un-folded spellings classify
`ddl`, which is what showed the loss was in the folding and not in the DDL arm. They are not
"probably fine" — they are exactly the sites a flip would have to re-derive by
hand, so they are counted and named rather than classified by guesswork. 330 further sites
are **partial**: the literal half carries the shape (e.g.
`"MATCH (op:Point)-[:" + safe_rel + "]->(t)"` is an adjacency read) and the digest shows `{}`/`???`
where the folded part was.

**Where they live** — the top files, which is also a flip's blast radius:

| sites | file |
|---|---|
| 389 | `tortoise/sdk.py` |
| 246 | `tortoise/hosted_api.py` |
| 93 | `tortoise/projection/__init__.py` |
| 54 | `tortoise/projection/entities.py` |
| 42 | `tortoise/projection/edges.py` |
| 32 | `tortoise/hosted_backup.py` |
| 25 | `tortoise/search_engine.py` |
| 24 | `tortoise/metering.py` |
| 21 | `tortoise/mcp_server.py` |
| 16 | `tortoise/commit_ops.py` |
| 16 | `tortoise/mining.py` |
| 16 | `tortoise/event_store.py` |

---

## 4. The flip order: frequency × simplicity

The order a campaign should take, derived from §3 rather than chosen:

| # | class | why here | size |
|---|---|---|---|
| 1 | `plain` reads already served by `record_serve` (`point-by-id`, `node-by-key`) | simplest shape (one node, one key) **and** the seam serving it already shipped with a parity rule | 2 reads, measured in §5 |
| 2 | `plain` reads by id-list (`WHERE n.id IN $ids`) | same simplicity, one predicate more; needs an IN-list corpus | a large share of the 599 |
| 3 | `plain` aggregates / counts | no traversal, but a fan-out difference is easy to get wrong → needs a larger corpus and a variance check | a subset of the 599 |
| 4 | `plain` writes | **not a Cypher→SQL move** — these disappear with the node when `#13083` makes the shape `record_only` | 287 |
| — | `adjacency` / `traversal` / `ep` / `fulltext` | **do not flip without a reopen on `#4051`** | 331 |

### The first candidate, measured

`point-by-id` — the anchored read behind `GET /v1/points/{id}`, already enumerated in
`record_serve.ANCHORED_READS` as **served**. Corpus: the shared edge corpus (a null property, a null
in an ORDER BY, unicode + pipe + trailing space, a retired row, an operator row, an empty tenant) in
**both** stores; 2,000 rows for the timing arm.

| arm | p50 | p95 |
|---|---|---|
| Cypher (`MATCH (n:Point {id:$id}) RETURN …`) | **5.14 ms** | 8.02 ms |
| SQL, **cold connect** per call (what `record_serve` does today) | **14.26 ms** | 16.60 ms |
| SQL, **pooled** connection (`#9558`'s state) | **0.95 ms** | 1.79 ms |

**Verdict: equal, and faster — behind the pooled connect only.** The diff is **empty** (§5) and the
pooled SQL arm is **5.4× faster** than the Cypher form. ⛔ The cold-connect arm is **2.8× SLOWER**
than Cypher, so *the same flip served on a cold connection would be a latency regression*: the win is
`record_serve` + the pooled `_default_connect`, not SQL by itself. And the SQL form is nowhere near
the cold-restore penalty (`0.03 s` index-dropped / `1.585 s` index-kept) — **0.95 ms is ~32× under
the cheaper penalty**, so a restore never pays this back.

`point-listing` (filter + order + limit) measured the same way: Cypher **5.27 ms**, SQL pooled
**1.85 ms**, cold **15.40 ms** — the same shape of answer, and the same NULL-ordering trap (§5).

**So the first flip is proposed, not taken, and it is a one-statement flip behind an existing seam.**
It is not in this PR: the harness authorises *this candidate*, and the flip should land with the
graph-side implementation deleted in the same change (`#13098` §3), which is a caller-visible decision
at `record_serve`'s `MODE_PREFER` arming — a placement decision `#13083` owns.

---

## 5. The differential harness — and the proof it can fail

`tools/cypher_diff_harness.py` runs a candidate's **Cypher** form and its **SQL** form against **the
same tenant data** in **both** stores, then diffs **rows · order · null handling · row shape**. It
prints the graph lane and the record DSN it used, and its exit codes are the verdict:

| exit | meaning |
|---|---|
| **0** | the diff is EMPTY — the two forms are the same answer |
| **1** | the diff is NON-EMPTY — every difference named by kind |
| **2** | **could not run** (no lane, no DSN, a missing corpus edge, an inapplicable mutation, no `psql`, a record schema that never built) — never a pass |
| **3** | **no verdict produced** — the invocation did not diff the two forms (`--bench` measures, `--list` lists). Never a pass either |

⛔ **`3` exists because the alternative was a lie.** `--bench` used to `return 0` — this tool's word
for *the two forms are the same answer* — before the corpus-edge check and without ever calling
`diff()`. A caller (or a future CI step) keying on `0` read a **timing run as agreement**, and a
corpus missing a declared edge was measured instead of refused. Both are the same defect class the
module header argues against ("a harness that cannot run must not read as agreement"), one branch
over (`#13098` review).

### The comparison rule, and why each half is there

* **Rows.** Count first (a dropped row is not a value difference), then per-value.
* **Order** — compared **only when the statement declares an order** (the candidate's `ordered` flag,
  never inferred from what the engines returned). An unordered statement is compared as a multiset;
  asserting a sequence there would red on a legitimate planner difference.
* **Null handling, three-way.** A property absent on a node and a column that is SQL NULL are the same
  answer; `''`, `0`, `false` and `'None'` are each **different** from it. This is not pedantry — it is
  the defect class this candidate actually has:
  > **MEASURED.** `ORDER BY n.created_at DESC` on the graph places a NULL `created_at` **FIRST**, and
  > Postgres' own default for `DESC` is also **NULLS FIRST**, so the two forms agree — *until* a
  > hand-port adds the well-intentioned `NULLS LAST`, which reverses the ROW ORDER while every value
  > still matches. A value-only diff cannot see that; this one reports `order` and names the rows.
* **Row shape** — the declared column list, compared name by name, so an extra, missing or renamed
  column is a difference even when every value matches.
* **Types** — a value's *family* must match (`number`/`str`/`bool`/`list`/`dict`/`null`);
  `Decimal` and `float` compare numerically inside the `number` family. A family change (int↔str,
  bool↔int) is a difference — that is what silent coercion looks like.

### The two runs (both required — a harness that never failed is not proven)

Run against a **real FalkorDB lane** (`tools/test_lane.py`, `docker://…:16407`) and a **real record
DSN** — Postgres 16 with the product's own `supabase/migrations/*.sql` applied
(`--bootstrap-record`), i.e. the real `public.point` / `public.node_identity` / `public.graphs`
schema, not a stub table:

| run | candidate | result |
|---|---|---|
| agreement | `point-by-id` | **diff EMPTY**, exit **0** |
| agreement | `point-listing` | **diff EMPTY**, exit **0** |
| agreement | `point-by-absent-id` | **diff EMPTY**, exit **0** — the EMPTY result: 0 rows on both sides, columns still compared |
| mismatch | `point-listing --mutate null-order` | **1 difference** (`kind: order` — the row set matches, the sequence does not), exit **1** |
| mismatch | `point-by-id --mutate drop-null` | **1 difference** (`row-count 1 vs 0`), exit **1** |
| refusal | `point-by-id --mutate null-order` | exit **2** — the mutation cannot apply, so it is refused rather than reported as a clean run |
| refusal | no `--graph-uri` / `--record-dsn` | exit **2** |
| no verdict | `--bench 2000` | exit **3** — a measurement is not an agreement verdict |

The corpus is an argument, not a convenience: every candidate **declares** the edge cases it cares
about (`requires`), and the harness reads the **seeded stores** back to confirm each one is present in
both — a pin that reads its own declaration cannot fail for the thing it names (`#11859`). The
EMPTY-result edge is the exception that proves the rule and is stated rather than implied: no `requires`
entry can assert an *absence*, so it is a **candidate** (`point-by-absent-id`) whose id is in neither
store, and the pin that keeps it honest is a test asserting that id stays out of the shared corpus. An
earlier cut of this doc described an `org-other` empty-**tenant** query that no candidate performed —
the edge was declared and never compared (`#13098` review F2).

**Bootstrapping the record (`--bootstrap-record`).** Supabase owns the `auth` schema and the
`anon`/`authenticated`/`service_role` roles, and the product's migrations reference all four. On a
bare `pgvector/pgvector:pg16` those references abort the chain that creates `public.node_identity`,
so `public.point` never materialises and every seed refuses; the harness therefore creates that
minimal surface first. **MEASURED** (2026-11-17, 85 committed migrations): without it **69 files
fail** and there is no `public.point`; with it **84/85 apply** and the record schema is complete (the
one remaining failure is `blog_cms.sql`, which needs Supabase Storage's `storage.buckets` and is not
part of the record). A failed file is reported, and the run is exit **2** only if `public.point` is
absent afterwards — a partial apply that builds the record is a pass, and `psql` not being on `PATH`
is `2` ("could not run"), never `1` ("the two forms differ").

⚠️ **What the harness does NOT prove**, stated rather than implied: it compares one candidate's own
two forms over one tenant's corpus. It does not compare against the *production* graph, it does not
measure retrieval quality (that is `#13099`'s instrument), and it cannot detect a **shared** defect —
if both forms answer the same wrong thing, the diff is empty and says so honestly.

---

## 6. What this lane does not decide

* **No flip is taken here.** The first candidate is *proposed with a measurement* (§4) and the harness
  authorises it; landing it deletes the Cypher form in the same PR, which is a caller-visible change
  owned by `#13083`'s placement table.
* **No shape §3 keeps is proposed for a move.** `traversal` (3), `ep` (32), `fulltext`
  (2) are `stays`, each citing its section. `adjacency` (294) is `measure`, not `move`.
* The text index is **not** re-decided: `#13099` measured the gate and §6.2's STATUS note records that
  the decision stands; adopting from that measurement is a reopen on `#4051`, not a lane's move.
* `cache_projection.py` and `cache_tier` are untouched — `#13083` owns them.

---

## 7. The pins (so this doc cannot drift silently)

`uv run python tools/cypher_inventory.py --check` re-runs the census and compares it with the counts
below; it exits **1** on drift (including a pin the tool no longer computes). That is what makes this
a census rather than a snapshot of one afternoon.

⛔ **THE PINS ARE ABSOLUTE COUNTS OF `tortoise/**`, SO THEY MOVE WITH THE BASE — and the refresh is
part of the PR that moves them.** A `pull_request` job checks out the **merge** commit, so a pin green
at this branch's own head can be red at the merge the moment `main` adds or removes a single
statement: this very PR was red that way (a branch green at `1295` measured `1301` on the merge, six
statements having landed on `main` after its merge-base). The procedure is not optional and has two
halves:

1. **Integrate before you measure** — fetch + fast-forward-merge `origin/main` into the branch,
   then re-cut the pins below in `docs/architecture/CYPHER-INVENTORY.src.md`, and re-check the prose
   tables in §0/§1/§3/§4, which quote the same numbers. ⛔ **Appendix A is NOT re-cut by
   hand**: it is appended from the tree at read time (`uv run python tools/cypher_inventory.py
   --render`), so there is nothing to regenerate and nothing to paste back.
2. **Re-run `--check` and commit the source's one-line pin update** in the same PR that added or
   removed the statement. A product PR that adds a query owns the pin update; the alternative (a
   census that only counts its own diff) is a snapshot wearing a census's name. ⛔ **The DOCUMENT is
   never committed** — `CYPHER-INVENTORY.md` is `--render`'s gitignored output, and committing it
   again is the conflict this file was split to remove (#13098).

⛔ **A cut whose ONLY effect is `files_scanned` is FOLDED into a neighbouring re-cut paragraph rather
than kept as its own heading, and that is a consolidation, not a loss.** When two cuts move the same
single operand on consecutive folds, the later one's paragraph carries the earlier one's rev and
reason in its own re-cut sentence (`#14423`'s `tortoise/drain_claim.py` is stated at `953c299c9b`'s
re-cut text, and `#14220`'s two embedder modules in the `Why 313 and not 310` clause below), because
two paragraphs whose only difference is the same `+1` on the same pin stop being a record and become
a restatement. ⚠️ So do NOT read `grep 'The cut this PR ('` as the population of main's cuts: a cut
missing from that list may be stated, re-derived, one paragraph over. A cut that moves any OTHER
pin, or any `file:line` row's payload, keeps its own heading.

**The re-cut this PR (`fix/11927-gate-followup`, the `#11927` follow-up) makes — SEVEN pins, and ⛔ NONE of them is this branch's: it repairs a drift `main`'s `#15117` introduced and no PR has owned since.** Measured on the tree that ships: `unresolved` 105→**103**, `shape_unresolved` 105→**103**, `shape_unresolved_unresolved` 105→**103**, `candidates` 595→**597**, `partial` 328→**330**, `shape_plain` 882→**884** and `shape_plain_read` 595→**597**; `sites` **1335**, `files` **104**, `files_scanned` **328**, `non_cypher_door_calls` **275**, `ast_door_calls` **1610** (= the unchanged 1335 + 275), `shape_plain_write` **287**, `adjacency` **294** (193/101), `ep` **32**, `ddl` **17**, `traversal` **3** and `fulltext` **2** are all UNCHANGED — which is why four pins move up TWO and three move down TWO while the site total sits still. ⛔ **THE DOOR PAIR READ 276 / 1611 AT THE BASE THIS CUT WAS FIRST TAKEN (`5ab9f09aec`) AND IT MOVED TO 275 / 1610 WITH `main`'S `#15125` (`e297d887457f`), NOT WITH THIS BRANCH:** the DR-org census PR replaced two single-page `source.query("organizations", …)` reads in `tortoise/backup_sweep.py` with one paginating call (`git diff 5ab9f09aec 13f112fd6b36 -- tortoise/backup_sweep.py` names two `.query(` removals and one addition, a net −1), and this branch adds no door call at all — which is what "unchanged" is a claim ABOUT. Stating the pair without that provenance reads as a figure that was always 275 on every tree it was ever measured on, and a reader who re-runs the command at `5ab9f09aec` finds 276. **This branch contributes NOTHING to the census's PINS, and that is measured rather than asserted**: `--check` reads all 25 pinned counts at this head, `sites` is **1,335** on both trees, and the drift is already present at `origin/main` `5ab9f09aec`. ⛔ **ONE QUALIFIER, and the earlier cut of this sentence got it wrong**: the row set is NOT byte-identical at the tree that ships. This PR's own lint repair (`fix(lint): the four findings #15117 left on main`, named by SUBJECT and not by a sha — a rebase rewrote that commit and the sha an earlier cut of this paragraph typed resolves on NO ref, and a replacement sha would be orphaned by the next rebase the same way) moved `belief_value`'s import into `navigation.py`'s first-party block, which took TWO lines out of that file above every statement site in it — so the four rows in `tortoise/navigation.py` carry their `file:line` keys at `:110`, `:127`, `:429`, `:531` here against `:112`, `:129`, `:431`, `:533` on `5ab9f09aec`. Their shape, verdict and statement text are unchanged and the row COUNT is the same **1,335**, which is exactly why no pin observes it; reproduce both lists with `grep -nE '\.(ro_)?(query|execute)\s*\(' tortoise/navigation.py` and the same grep over `git show 5ab9f09aec:tortoise/navigation.py`. It was introduced by `main`'s `#15117` (`c50f38d3cf`, `explore_connections` — one walk, two views): on `#15117`'s parent `b65ea7c06d` the tool reads `unresolved` **105** and on `c50f38d3cf`'s tree **103**, and the movement is ENUMERATED rather than differenced — two label-anchored view lookups in `tortoise/navigation.py` (`MATCH (n:{}) WHERE n.{} = $eid RETURN '{}' AS label, properties(n) …` and `MATCH (n:{}) WHERE n.{} IN $ids RETURN n.{} AS k, labels(n) …`) become statically resolvable `plain` READS, each a `candidate:SQL-shaped` and each `partial` for the `{}` label marker, while the unresolved sites at `navigation.py::entityProfile` and `tortoise/sdk.py::TortoiseSDK._expand_relationships` go away and a NEW unresolved site appears at `navigation.py::walk` (`unresolved` 3→2 in `navigation.py`, 18→17 in `sdk.py`). ⛔ The DOOR population is unchanged, so §1's `rg` reconciliation is NOT re-cut: the same walk moved ONE door call into `navigation.py` (**3**→**4**) and took ONE out of `tortoise/sdk.py` (**394**→**393**) — `git show <sha>:tortoise/navigation.py | grep -cE '\.(ro_)?(query|execute)\s*\('` reproduces each pair in the tree it names — a net of ZERO across the SAME **115** files, which is why every DOOR-POPULATION figure above holds. ⛔ **AND THE ONE DOOR PIN THAT DID MOVE HERE IS NOT THIS BRANCH'S EITHER — `main`'s `#15125` moved it, and it is measured rather than assumed:** that PR certified the DR org census by replacing two single-page `source.query("organizations", …)` reads with one paginating call (`git diff 5ab9f09aec 13f112fd6b36 -- tortoise/backup_sweep.py` shows exactly two `.query(` removals and ONE addition), so `non_cypher_door_calls` 276→**275** and `ast_door_calls` 1611→**1610**, which is why §0's door rows read **275** / **1610** while §1's deck reads **1,665** occurrences and closes as `1,665 − 55 = 1,610 = 1335 + 275`. ⛔ Stated as a DELTA OF TWO READINGS and not as this branch's work: `--check` reports no door pin in the drift set at the base (the seven drifting pins are the `plain`/`unresolved` pair and their two companions), and this branch's own diff adds no door call at all. §0's and §3's prose is re-cut with the pins it explains (the finding's `44.6 %` → **44.7 %**, which is 597 of 1335; the two `595` references → **597**; `105 sites hand a door` → **103**; `327 further sites are partial` → **330**), and ⛔ while those tables were open TWO §4 cells that the pins did NOT move are corrected because they contradicted §3's own reading (`#14625`'s lesson: a green `--check` over stale prose is a false PASS) — `plain` write size **288** → **287** and the `adjacency`/`traversal`/`ep`/`fulltext` size **330** → **331**. Re-derived by RUNNING `tools/cypher_inventory.py --check` at this head, never by arithmetic on the markers; this is the same repair `#14068` and `#14222` made in their own cuts, and it takes `main`'s `differential` job green again. ⛔ **AT THIS REBASE THE PIN RE-CUT IS A NO-OP IN THE DIFF, and that is `main`'s repair landing first rather than a deletion here:** `--check` prints `25 pinned counts match` at `origin/main` `e525e5995dd` as well as at this head, `git diff origin/main..HEAD -- docs/architecture/CYPHER-INVENTORY.src.md` contains ZERO `<!-- cypher-inventory:… -->` lines, and the three readings this paragraph turns on — `sites` **1335**, `partial` **330**, `non_cypher_door_calls` **275** — are the SAME at both trees (`--json` run in a detached worktree AT that base). The seven-pin movement above is this branch's own history against `5ab9f09aec`; a reader re-deriving the SHIPPED diff finds no anchor move, because `main` had already taken the pins to `884` / `597` / `103` / `330` by the time this branch was rebased. What the diff still moves is the PROSE that explains them — §3's narrative, §4's two size cells and §1's deck.
**The cut this PR (#13094, `fix/13094-graphevent-record-home`) makes — ONE scanned product file that carries NO Cypher and SEVEN non-Cypher door calls, so no statement pin moves — re-cut by RUNNING `tools/cypher_inventory.py` on this tree, never by arithmetic on the markers.** `tortoise/event_record.py` is the change feed's record home (`#13094` steps 1–2): the mirror's one `INSERT`, the three record reads (`record_rows`, and the two aggregates inside `record_span`) and the three savepoint statements that scope those reads (`SAVEPOINT`, `ROLLBACK TO SAVEPOINT`, `RELEASE SAVEPOINT` — the review's P1: the read must not end the CALLER's transaction) are all Postgres `execute` calls, which the census folds to `non_cypher_door_calls` — so `files_scanned` 322→**323**, `non_cypher_door_calls` 269→**276** and `ast_door_calls` 1603→**1610** (= the unchanged 1334 + 276), while `sites` **1334**, `files` **103**, `candidates` **594**, `unresolved` **105** and every shape pin are UNCHANGED, because nothing here issues Cypher: the module never touches the graph, and the graph write it shadows stays where it was. ⛔ `partial` reads **327** at this merged tree and does NOT move from this file, and saying it did would be wrong twice: `partial` counts classified CYPHER sites (`tools/cypher_inventory.py`'s `"partial": sum(1 for s in sites if s.partial)`), and this module contributes none — the 321→324 movement this document already records at the `#14592` row belongs to main's `entity_reads.py`, and the 324→327 movement between that cut and this merge of `origin/main` belongs to `main`'s `#14943` (`#13450`'s `tortoise/sdk.py` arms, three sites that now take their currency predicate from `f"WHERE {_terminal_excluded('n.status')} …"` instead of spelling the terminal vocabulary inline, so the `{}` folding marker enters their digest — the same class, not a re-classification). The pin is re-derived by RUNNING the tool at this head rather than carried from either parent: `main` read 327 and this branch's own base read 324, so a resolution that picked either side would be right by luck and wrong in the record. §1's `rg` reconciliation moves by exactly those seven door calls and one file: door **1,665 / 114** (was 1,658 / 113), `− 55` unchanged, `= 1,610` on door-call lines, closing at `1334 + 276`; the verb predicate reads **2,420 / 154** and is untouched by this cut in substance (the module carries no `MATCH`/`MERGE`). ⛔ THE FIGURES ABOVE ARE `--json`'s own output at this head and `--check` prints `25 pinned counts match` on it; Appendix A gains NO row for `tortoise/event_record.py` (it lists SITES, and this file contributes none), but every `tortoise/event_store.py` and `tortoise/record_projection.py` row is re-derived rather than carried, because this PR edits both files above their sites.

⛔ **RE-CUT AT THE MERGE with `origin/main` `75bcb97b1a` — the pins are the tool's readings at the MERGED tree, never arithmetic across the two parents.** `--json` at the merged tree reads `files_scanned` **324** (`git ls-tree -r --name-only HEAD tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` reads **324** and the tool's `py_files` AGREES, so the figure is not an enumeration artefact), and `--check` prints **25 pinned counts match** over the resolved index — `sites` **1334**, `files` **103**, `unresolved` **105**, `candidates` **594**, `partial` **327**, `non_cypher_door_calls` **273**, `ast_door_calls` **1607** and every shape and shape-role pin hold, so the ONLY pin this merge moves is `files_scanned`. The `+1` is ATTRIBUTED, not assumed: 322 at the merge base plus ONE scanned product module on each side — `tortoise/confidence_comparison.py` (`main`'s `#14925`, whose other added `.py` paths live outside `tortoise/`) and `tortoise/event_record.py` (this branch) — is 324, which is why neither parent's 323 could be picked. §1's deck is re-measured at the same tree rather than carried: door **1,662 / 114** whole-text (bare `rg` over `tortoise/` **1,668 / 115**, the same **6**-occurrence one-test-module gap), verb **2,420 / 154** against `rg -io`'s line-based **2,406 / 153**, the **14**-occurrence cross-line gap UNCHANGED (re-enumerated by keeping only whole-text matches whose span contains a newline), the verb-at-end-of-line scan **190** with its other **176**, the case-sensitive pair **2,127** / **2,130** and the `-t py` pair **2,129** / **2,409** — so `main`'s own re-cut of the verb row (`2,421`→`2,420`, its `188`/`174`→`190`/`176` and its case-sensitive/by-file halves) is RE-VERIFIED here rather than re-worded. ⚠️ Neither side of the conflict could state the merged reading: `main` carried door **1,658 / 113** over **323** files and this branch carried **1,662 / 114** over **323**, while the merged tree reads **1,662 / 114** over **324** — this branch's four door calls on `main`'s population, plus `main`'s one added scanned file.
⛔ **A LATER RE-CUT AT THIS BRANCH'S OWN HEAD MOVES TWO PINS, and it is the review's P1 that moves them** (this paragraph supersedes the `non_cypher_door_calls` **273** / `ast_door_calls` **1607** pair in the merge paragraph above — those remain the reading at THAT merge, which is what it was written about). `record_rows`/`record_span` no longer END the caller's transaction with a bare `conn.rollback()`; they scope the tenant GUC inside `SAVEPOINT tortoise_graph_event_read` and close it with `ROLLBACK TO SAVEPOINT` + `RELEASE SAVEPOINT`, so the three statements are three more Postgres `execute` calls and the census folds them into the same population as the reads: `non_cypher_door_calls` 273→**276**, `ast_door_calls` 1607→**1610** (= the unchanged 1334 + 276), door occurrences 1,662→**1,665** across the SAME **114** files, `−55` unchanged, `= 1,610` on door-call lines. `sites` **1334**, `files` **103**, `partial` **327**, `files_scanned` **324** and every shape pin are UNCHANGED — the three statements are not Cypher. Re-derived by RUNNING `tools/cypher_inventory.py` at this head (`--check`: `25 pinned counts match`), never by arithmetic on the markers; the delta is ATTRIBUTED rather than assumed: `grep -cE '\.(ro_)?(query|execute)\s*\(' tortoise/event_record.py` reads **7** here and **4** at `459b06d97c`, and the three new matches are the savepoint prologue, the rollback-to and the release.
**The cut this branch (`feat/14910-integration-12`, `#14910` stages 1+2) makes — TWO new statement sites, both `adjacency`, plus ONE scanned product file that carries none — re-cut by RUNNING the tool on this tree, never by arithmetic on the markers.** `tortoise/sdk.py`'s capture fold gains the stage-2 SOURCE read and the stage-2 source ATTACH: `MATCH (n:Point) WHERE n.id IN $ids MATCH (n)-[:extractedFrom]->(s:Source) RETURN n.id, s.url` (one hop, fixed length → `adjacency`, **read**) and `MATCH (p:Point {id:$pid}), (s:Source {url:$url}) MERGE (p)-[:extractedFrom]->(s)` (the same one-hop family → `adjacency`, **write**). So `sites` 1332→**1334** and `adjacency` 293→**295** (read 192→**193**, write 101→**102**), while `plain` **880** / `candidates` **594** and every other shape are unchanged — ⛔ neither new site is a migration candidate, because an `extractedFrom` edge is a graph relation the record store does not hold, which is the `#13082` metric and NOT this census's. `files` stays **103** (`tortoise/sdk.py` already carries sites) and `files_scanned` 319→**320**: the new module is `tortoise/batch_normalise.py` (the stage-1 planner — a pure function over the embed list and the S3 candidate rows, issuing no Cypher and importing no store client), the same class of move `#14284`'s `relation_guards.py` and `#14222`'s `projection_worker.py` made. ⛔ **FOLDED IN — the same branch's stages 3+4, which move `files_scanned` and NOTHING else, so this is one cut rather than a neighbour that differs by a single operand** (§7's own rule: *a cut whose ONLY effect is `files_scanned` is folded into a neighbouring re-cut*). `tortoise/connection_dispatch.py` (the stage-3 type-dispatched search) and `tortoise/admission.py` (the stage-4 admission test) are product surface and the census SCANS them, so `files_scanned` 320→**322**; both are pure planners over the capture's own embed list — they issue no Cypher and import no store client, which is why `sites` **1336**, `files` **103**, `candidates` **594**, `partial` **324**, `unresolved` **105**, `non_cypher_door_calls` **269**, `ast_door_calls` **1605** (= 1336 + 269) and every shape and shape-role pin are unchanged and `--check` reads green (**25 pinned counts match**). Measured, not assumed: `grep -cE '\b(MATCH|MERGE)\s*\(|\.(ro_)?(query|execute)\s*\('` on each new module reads **0**, so no Appendix A row is added and no existing row moves; §1's `rg` predicates are therefore unchanged too (**1,660 / 113** door, **2,409 / 153** verb, with the 14-occurrence whole-text gap untouched) — only their POPULATION wording moves (320→**322**), which is the one figure in §1 that is a count of files rather than of matches.

⛔ **RE-CUT AT THE MERGE with `origin/main` `5aa5ea49506e` — the pins are the tool's readings at the MERGED tree, never arithmetic across the two parents.** `HEAD` changed the census (this branch's two `adjacency` sites) and `main` changed it too (the eval's own PR), so the two contributions are measured, not summed: `--json` at the merged tree reads `sites` **1334**, `plain` **881** (read **594**, write **287**), `adjacency` **294**, `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2**, `unresolved` **105**, `candidates` **594**, `partial` **324**, `files` **103**, `files_scanned` **322**, `non_cypher_door_calls` **269** and `ast_door_calls` **1603** (= 1334 + 269); `--check` reads **25 pinned counts match**. ⚠️ The conflict on this file was resolved by TAKING THIS BRANCH'S TEXT and RE-DERIVING every pin from a run on the merged tree (§7's own rule for a generated file) — `main`'s side of the conflict carried `sites` **1333** / `plain` **881** (594 read, **287** write) / `ast_door_calls` **1602**, so the merged reading `1334 / 1603` is ONE more site than `main`'s and ONE fewer than this branch's pre-merge `1335` (the peer fixer's writer conversion retired one of this branch's own sites, which is recorded in its commit and above). `files_scanned` is unchanged from this branch's cut (**322**) and the DDL/shape-and-role matrix is unchanged at the merge. Appendix A is regenerated by `--render` from this source at the tree that ships, so it carries no stale rows. `non_cypher_door_calls` **269**, `unresolved` **105**, `partial` **324** and `ast_door_calls` 1601→**1603** (= 1334 + 269) follow the two sites. §1's reconciliation moves with exactly the two door calls and the two `MATCH (`: door **1,656 / 113**→**1,658 / 113** whole-text and bare **1,662 / 114**→**1,664 / 114**, verb **2,416 / 153**→**2,421 / 154** whole-text (`rg -io` line-based **2,403 / 152**→**2,408 / 153**), with the 13-occurrence cross-line gap UNCHANGED — neither new statement is a cross-line match. ⛔ The verb's FILE count moved by one while this branch added no `MATCH (` to a file that lacked one: read it as the doc's previous figure having been taken one tree earlier, which is why the pins are re-derived from a run and not differenced. Appendix A is regenerated with `--markdown` at this tree.

**The cut this PR (#5058, `fix/5058-call-cost`) makes — ONE scanned product file that carries NO statement, so exactly one pin moves.** `tortoise/token_rates.py` is the committed, versioned rate book, moved out of `tools/longmem_eval/costing.py` (which now re-exports it) so the PRODUCT can price a provider-silent extraction call at the seam where the cost is accumulated — before this, a route that reports no `usage.cost` left `cost_usd: 0.0` on every billable call, 47 of 47 on the T1–T5 run (`#5058`, recurrence on `#14812`'s evidence). The module sits under `tortoise/`, so the census SCANS it: `files_scanned` 318→**319**, the same class of move `#14011`'s `usage_signal.py` and `#14222`'s `projection_worker.py` made. Every other product pin is unchanged and `--check` reads green (**25 pinned counts match**): `files` **103**, `sites` **1332**, `unresolved` **105**, `candidates` **594**, `partial` **324**, `non_cypher_door_calls` **269**, `ast_door_calls` **1601** (= 1332 + 269), and every shape and shape-role pin. It issues no Cypher and calls no door — measured, not assumed: `rg -o '\.(ro_)?(query|execute)\s*\(' tortoise/token_rates.py | wc -l` reads **0** and `rg -io '\b(MATCH|MERGE)\s*\(' tortoise/token_rates.py | wc -l` reads **0** — so no Appendix A row is added, and none is re-derived either (this branch touches no module that carries a site). Measured on the COMMITTED tree with the index RESOLVED, which is this section's standing requirement: `git ls-tree -r --name-only HEAD tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` reads **319** and the tool's own `--json` reports `files_scanned` **319** — the two AGREE — and `--check` printed DRIFT for `files_scanned` alone (`doc=318 tool=319`) before this re-cut, which is the drift the `differential` job reported. ⛔ **This branch's base IS `origin/main` (`1d950e84ec4d`, 0 commits behind), so the tree measured here is the merge tree and no cross-base integration was owed.** ⛔ **The cut contributes ZERO occurrences of either §1 predicate, and §1's verb halves are therefore NOT attributed to it:** `git diff origin/main...HEAD -- tortoise/ | grep '^+' | grep -ciE '\b(MATCH|MERGE)\s*\('` reads **0** and the door form reads **0**. Those halves are RE-MEASURED at this base rather than carried anyway, because they had drifted: the tool's whole-text verb total **2,414 → 2,416**, `rg -io` over the population **2,401 → 2,403**, the case-sensitive pair **2,124 → 2,125** and **2,404 → 2,406**, and the no-type-filter pair **2,491 → 2,493** — a `+1` the case-sensitive predicate sees and a `+2` the case-insensitive one does, which landed on `main` between this section's previous cut base (`1aef0b618bcf`) and this one. ⚠️ **That drift is UNPINNED, which is why `--check` was green over it** — the verb total is not one of the 25 pins — and it is NOT this PR's to attribute; both gap identities §1 states are UNCHANGED by it (13-occurrence whole-text gap: 2,416 − 2,403; 87-occurrence no-type-filter gap: 2,493 − 2,406, whose enumerated `*.ts`/`*.mjs`/`*.sh` breakdown still sums to 87). ⛔ **FOLDED IN: the `#14923` cut (PR #14925), the same single operand and nothing else** — folded here rather than given its own heading, which is this section's stated rule for a cut whose only effect is `files_scanned`. `tortoise/confidence_comparison.py` — the validated `P(B>A)` arithmetic `SUPPORT-DRIFT.md` §4.2 now cites — is product surface and the census SCANS it, so `files_scanned` 322→**323** and no other pin moves: `sites` **1334**, `files` **103**, `unresolved` **105**, `candidates` **594**, `partial` **327**, `non_cypher_door_calls` **269**, `ast_door_calls` **1603** (= 1334 + 269), `shape_plain` **881** (594 read, 287 write), `adjacency` **294**, `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2** all hold, because the module issues no Cypher and calls no door. ⛔ **The `+1` is ATTRIBUTED, not assumed, at THAT cut's head** (the reading is historical and is labelled as such: at this head the same command also names this PR's own `tortoise/event_record.py` as an `A`, which is why a `...HEAD` predicate cannot be read as a per-cut attribution): `git diff --name-status origin/main...HEAD -- 'tortoise/'` named `tortoise/confidence_comparison.py` as the ONE added path there, and both §1 predicates read **0** on it — `grep -cE '\.(ro_)?(query|execute)\s*\('` **0**, `grep -ciE '\b(MATCH|MERGE)\s*\('` **0** — so no Appendix A row is added and none is re-derived. ⚠️ **This is a MERGE RESOLUTION, so the pins are the tool's readings at the MERGED tree and never arithmetic across the parents.** `main` had its own cut in flight (`#14910`'s two `adjacency` sites, then its fix lane retiring one), so the conflicted pins were re-derived from a run at this head rather than picked from a side: `git ls-tree -r --name-only HEAD tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` reads **323** and the tool's own `--json` reports `files_scanned` **323** — the two AGREE — and `--check` printed DRIFT for `files_scanned` alone (`doc=322 tool=323`) before this re-cut and prints `25 pinned counts match` after it. ⛔ **The verb row is not this cut's:** the tool's whole-text total reads **2,420 / 154** at this head and identically at `origin/main`'s own tree, and §1's row now carries that reading — the one-unit move from its previous **2,421** whole-text / **2,407** `rg` pair is `main`'s retired statement, not this cut's, which adds no `MATCH`/`MERGE` occurrence.

**Re-cut at the merge with `origin/main` `953c299c9b`, where `files_scanned` reads `313` and NO OTHER PIN MOVED.** ⛔ **FOLDED IN: `#14607`'s cut, the same single operand and nothing else.** Three more scanned product modules — `tortoise/mcp_selfcheck.py`, `tortoise/harness_onboard.py`, `tortoise/recall_neighborhood.py` — none of which carries a door call, so `files_scanned` **314 → 317** on `main`'s OWN trees — `git ls-tree -r --name-only <sha> tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` reads **314** at `29bb16b5b6b4` and **317** at `4b2fba3e8aa08` — the two filters are the POPULATION, not decoration: the bare `ls-tree` over `tortoise` lists **346** and **349** paths there (it is every file type under that prefix), so a reader who drops them re-derives a number this sentence never claimed, and this branch adds no scanned file of its own, so its merge trees take the same `+3` — while `sites` **1327**, `files` **102**, `partial` **321** and every shape and shape-role pin stay put (measured with the tool's own `--json` at this head; `--check` reads green with 25 pins matching). ⛔ **TWO of the three are NOT verb-free, and saying so is the point** (an earlier cut of this paragraph said one, which was false): `tortoise/harness_onboard.py` carries ONE case-insensitive `MATCH`/`MERGE` occurrence — the comment `# ── Config merge (idempotent, …)` — and `tortoise/mcp_selfcheck.py` carries ONE (`_INTERP_NAME_RE.match(body)`, a regex call and not a graph verb, which is exactly why a NAME-based predicate cannot be read as a statement count); only `tortoise/recall_neighborhood.py` is verb-free. §1's UNPINNED verb figures therefore move to `rg -io` **2,390 / 151** and the tool's whole-text **2,403 / 152**, while NO pin moves, because the verb count is not one of the 25 (`sites`, `files`, `files_scanned`, `unresolved`, `candidates`, `non_cypher_door_calls`, `ast_door_calls`, `partial`, and the shape/role matrix). `non_cypher_door_calls` reads **267** at this tree, not the **266** this paragraph used to carry: `main`'s `#14552` moved it (and `ast_door_calls` **1594**) with `record_read.py`'s Postgres `cursor.execute` — a different operand from this cut's, which is why the two are stated apart rather than summed. `main`'s `#14423` added `tortoise/drain_claim.py` (the per-spool drain claimer), which is product surface carrying no door call and no `MATCH`/`MERGE`, so it moves the scanned-file count and nothing else: `sites` **1327**, `files` **102**, `unresolved` **105**, `candidates` **589**, `partial` **321**, `non_cypher_door_calls` **266**, `ast_door_calls` **1593** and every shape and shape-role pin are unchanged. Measured, not inferred: `git ls-tree` on the COMMITTED tree reads **313** and the tool's own `--json` agrees, and `--check` prints DRIFT for `files_scanned` alone. Appendix A was regenerated with `--markdown` at the merged tree and is byte-identical to it. ⛔ **Re-cut AGAIN at the merge with `origin/main` `29bb16b5b6b4` — PR #14625's conflict resolution — where `files_scanned` reads `314` and NO OTHER PIN MOVED.** `main`'s `#14344` cut (shipped in PR #14597) added `tortoise/expansion_merge.py` (the RRF fusion of the expansion's second pass over the residue ratchet), which is product surface carrying no door call and no `MATCH`/`MERGE` — `grep -cE 'MATCH|MERGE|\.query\(|\.ro_query\(|\.execute\(' tortoise/expansion_merge.py` reads **0** — so it moves the scanned-file count and nothing else: `sites` **1327**, `files` **102**, `non_cypher_door_calls` **267**, `partial` **321** and every shape pin are unchanged, and `--check` printed DRIFT for `files_scanned` alone. Measured on the COMMITTED tree with the index RESOLVED, which is the trap in the paragraph below: `git ls-tree -r --name-only HEAD tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` reads **314** while the tool's own `--json` reports `files_scanned` **314** — the two AGREE, so neither reading is an enumeration artefact. The `+1` is ATTRIBUTED, not assumed: the same `ls-tree` list at this branch's PRE-merge head (`79193d01a52d`) reads **313**, and `diff` of the two lists is exactly one added path, `tortoise/expansion_merge.py`. Its own cut — the `+1`'s two re-cuts (`e627ca893`, `a29b5f24ce95`), the separability of `main`'s move from this branch's, and the reason the module sits in its own file — is the `#14344` paragraph below, so it is recorded there rather than restated here. ⛔ **Re-cut at the merge with `origin/main` `4b2fba3e8aa08` — PR #14625's REBASE, conflict resolved by keeping this document's deletion — where `files_scanned` reads `317` and NO OTHER PIN MOVED.** `main`'s `#14607` (PR #14617, the MCP onboarding/self-check) added THREE scanned product modules — `tortoise/harness_onboard.py`, `tortoise/mcp_selfcheck.py` and `tortoise/recall_neighborhood.py` — none of which carries a door call or a Cypher statement, so `sites` **1327**, `files` **102**, `unresolved` **105**, `candidates` **589**, `partial` **321**, `non_cypher_door_calls` **267** and `ast_door_calls` **1594** are unchanged, and `--check` printed DRIFT for `files_scanned` alone. Measured on the COMMITTED tree with the index RESOLVED: `git ls-tree -r --name-only HEAD tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` reads **317** and the tool's own `--json` reports **317** — the two AGREE — and `diff` of that list against this branch's pre-rebase head (`9e274081f94a`) is exactly the three added paths, so the `+3` is ATTRIBUTED rather than assumed. §1's door predicate does NOT move (**1,648 / 112**, bare **1,654 / 113**), because none of the three carries a `.query(`/`.execute(`; the VERB predicate moves by **+2 occurrences across +2 files** (**2,401 / 150** → **2,403 / 152**), and both hits are the case-insensitive upper-bound class §1 already names rather than statements — `harness_onboard.py`'s prose `Config merge (idempotent, …` and `mcp_selfcheck.py`'s `_INTERP_NAME_RE.match(body)` — so §1's `rg` half moves with the tool (**2,388 / 149** → **2,390 / 151**, `-t py` **2,391** → **2,393**, no-type-filter `-i` **2,478** → **2,480**) while its 13-occurrence one-file whole-text gap is UNCHANGED, neither new hit being a cross-line match, as are the case-sensitive **2,114** / **2,116** and verb-at-end-of-line **185** figures. The `--all-surface` row is re-derived at this head rather than carried (**9,230 / 860 / 2,599**, sites and carrying files identical to the base's `9,230 / 860 / 2,593`).  ⛔ **Re-cut at the merge with `origin/main` `1aef0b618bcf` — PR #14625's SECOND conflict resolution — where EIGHT pins move and the whole move is ATTRIBUTED to ONE landed PR.** `main`'s `#14592` (PR #14593, REST read parity) added `tortoise/entity_reads.py` — a NEW scanned product module carrying FOUR `plain` READS, three of them `{}`-interpolated — and ONE more `plain` read in `tortoise/event_store.py`, so `sites` 1327→**1332**, `files` 102→**103**, `files_scanned` 317→**318**, `candidates` 589→**594**, `shape_plain` 875→**880** (read 589→**594**, write **286** unchanged), `shape_plain_read` 589→**594**, `ast_door_calls` 1594→**1599** (= 1332 + the unchanged 267 non-Cypher calls) and `partial` 321→**324** (the three `{}` sites), while `unresolved` **105**, `non_cypher_door_calls` **267**, `adjacency` **293**, `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2** and every other shape and shape-role pin hold. The `+5` is ATTRIBUTED, not inferred: the appendix at `071710aea1b8` (this branch's prior merge base) tallies **1327** rows against **1332** at `origin/main` `1aef0b618bcf`, and `diff` of the two per-file tallies is exactly `tortoise/entity_reads.py` **+4** (a path that did not exist) and `tortoise/event_store.py` **15→16**. Measured on the merged tree with the index RESOLVED — ⚠️ over the UNRESOLVED index the same tool read `sites` **1820** / `files_scanned` **322**, the conflicted-path double-count this section records, so no number above was taken before the resolution was staged; `--check` then prints `25 pinned counts match`. §1's UNPINNED predicates move with the same two files and are re-measured rather than carried: door **1,654 / 113** (bare `rg` over `tortoise/` **1,660 / 114**) with its no-call residual 54→**55**, so the reconciliation now reads `1,654 − 55 = 1,599 = 1332 + 267`; `entity_reads.py` carries **five** door-pattern occurrences for **four** classified sites, and the fifth is a docstring QUOTING the `CREATE INDEX` form it does not issue — the upper-bound class §1 names, and why the residual moved by one when the sites moved by five across these two files (+6 occurrences total: five here, one in `event_store.py`) — while the verb predicate moves to `rg -io` **2,401 / 152** against the tool's whole-text **2,414 / 153**, its 13-occurrence one-file gap UNCHANGED, and the verb-at-end-of-line scan stays **185**. §1's `--all-surface` row is re-derived at THAT base rather than carried (**9,236 / 862 / 2,601** at `1aef0b618bcf`, against **9,230 / 860 / 2,599** at `4b2fba3e8aa08`) — and ⛔ **this sentence is not the live reading**: that row moved one base later, to **9,237 / 863 / 2,602** at `c1c8df1a3817`, and §1's mode table is where the shipping figure lives — its `--all-surface` row — the LIVE reading there is this head's, not the pair quoted above. ⛔ NOT §0's table: that one carries only the PRODUCT census and has no `--all-surface` row at all, so a reader sent there lands ~7,900 rows away from this figure. Quoting a figure out of this paragraph is how the row's own chain of stale markers was built, which is why the direction is stated here rather than left to the reader. ⛔ The paragraph below describes an EARLIER base of this same branch and is deliberately NOT re-cut — this section's stated convention.

**The cut this branch (`feat/14219-batches`, PR #14415) makes — ONE scanned product file that carries NO census-visible statement, so exactly one pin moves; and its FIFTEEN real Cypher statements are ⛔ OUTSIDE this census, filed as `#14422` and stated here rather than implied.** `tortoise/batch_ingest.py` (`#14219` F4's bulk-ingest layer — the `:IngestBatch` / `:IngestBatchItem` bookkeeping, its per-item state machine and the drain) is product surface and the census SCANS it, so `files_scanned` 308→**309**, the same class of move `#14222`'s `projection_worker.py` and `#14284`'s `relation_guards.py` made. Every other product pin is unchanged and `--check` is green (**25 pinned counts match**): `files` **102**, `sites` **1327**, `unresolved` **105**, `candidates` **589**, `partial` **321**, `non_cypher_door_calls` **262**, `ast_door_calls` **1589**, and every shape and shape-role pin. ⛔ **That green is a false PASS for the new module, and the exclusion is the point of this paragraph:** `put_batch`, `put_batch_if_state`, `get_batch`, `list_recent_batches`, `put_item`, `put_item_if_state`, `items`, `get_item`, `batch_counts` and `find_settled_by_content_key` each issue ONE `MERGE`/`MATCH` on `:IngestBatch` / `:IngestBatchItem`, `discard` issues TWO (`MATCH … DETACH DELETE` of the item rows, then of the batch row), and `pending_batches` issues ONE statement carrying TWO — fifteen statements, every one keyed on `id` or `(batch_id, org_id)` with no traversal, no adjacency, no fulltext and no EP (the `plain` shape by §2's precedence) — but they hand them to an INJECTED callable (`GraphBatchStore._q` → `self._query(...)`, wired to `proj.g.query` in `hosted_api.py::_batch_store_for`), and §1's door predicate matches `.<query|ro_query|execute>(` only, so `self._query(` matches NOTHING and the documented **over-report** arm does not reach them either (it counts a site whose STATEMENT is unresolvable, and here the door CALL itself is invisible). `#14422` records the defect and the same blind spot on `subgraph.py` (8 more statements); ⛔ a reader who takes this module's Cypher surface from `sites` will miss all fifteen, and the enumeration above is the only place they are written down. §1's `rg` reconciliation MOVES while `sites` does not, which is the tell: the verb predicate counts sixteen occurrences (`rg -io` **2,385** across **149** files; case-sensitive **2,111**; `-t py` with the test-module exclusion dropped **2,111** and `-i` **2,386**; no type filter **2,112** and `-i` **2,468**), the tool's own whole-text verb total **2,398** over **150** files, while the door predicate stands at **1,647 / 112**. ⛔ **A VERB is not a STATEMENT, and the difference is the trap that produced this re-cut.** An earlier cut of this paragraph tallied "the nine occurrences" and landed low twice over, because two methods issue more than one verb: `discard` issues **two separate** `MATCH … DETACH DELETE` statements, and `pending_batches` issues **one** `UNION` statement that carries **two** `MATCH` clauses — and ⛔ **neither statement is cited by `file:line` here, deliberately**: this document used to, and every cite rotted on the next merge (the pair was written as `:919`/`:923`, re-cut to `:1140`/`:1144`, re-cut to `:1141`/`:1145`, and read `:1150`/`:1154` by the time the next reviewer opened it). At the head this paragraph was cut at the module reads **fifteen** statements carrying **sixteen** verb occurrences, and ⛔ neither number travels: re-take the pair at the head you ship with `grep -c 'self\._q(' tortoise/batch_ingest.py` for the statements and `rg -io '\b(MATCH|MERGE)\s*\(' tortoise/batch_ingest.py | wc -l` for the occurrences — a re-cut that follows a statement tally (or a `before→after` delta written in this document) lands one or two low, which is how the eight verb figures below §1 went stale at `80899d84eb6` and stayed stale until a fresh-context reviewer measured them. Appendix A is regenerated with `--markdown` at this branch's tree: **244 rows re-derived, all of them `tortoise/hosted_api.py`**, because this branch edits that file and every site below the edit moved (no row added, none removed — 1,329 lines either side). ⛔ **RE-CUT ONCE MORE AT THE MERGE with `origin/main` `0fbfbb5b21`, because that base had itself added a scanned file (`tortoise/capacity_notice.py`, 4 non-Cypher Postgres door calls and no Cypher site) — so the tree that ships reads `files_scanned` **310**, `non_cypher_door_calls` **266** and `ast_door_calls` **1593** (`1327` classified + `266`), and §1's door predicate **1,647 / 112** (bare `rg` over `tortoise/` **1,653 / 113**), while the verb figures are UNCHANGED by that file (**2,385 / 149** line-based, **2,398 / 150** whole-text) because it issues no `MATCH`/`MERGE`. The two files' contributions are separable rather than summed: `batch_ingest.py` moved `files_scanned` +1 and NOTHING else (no site, no door call, sixteen verbs), `capacity_notice.py` moved the door predicate +4/one file, `non_cypher_door_calls` +4 and `files_scanned` +1 — that is why `310 − 309` is two files and not one. ⛔ **RE-CUT AT THIS MERGE, on the COMMITTED tree with the index RESOLVED: `files_scanned` reads `313` — and NO OTHER PIN MOVED.** Why `313` and not `310`: `main`'s `#14186` (embedder seam batching) added `tortoise/embed_seam.py` and `tortoise/embed_worker.py`, and `main`'s later folds added further scanned product modules (`tortoise/drain_claim.py` from `#14423` among them), and this head carries all of them — `git ls-tree -r --name-only HEAD tortoise | grep '\.py$'` minus `tortoise/test_*.py` is **313**, and the tool's own `--json` says `files_scanned` **313** on that same tree, so the two agree by construction rather than by a re-read. ⚠️ A `312` read on an EARLIER tree of this branch WAS a measurement artefact, and that is the trap worth keeping: `surface_files()` enumerates through `git ls-files`, which reads the INDEX, so over an UNMERGED index a conflicted path is listed once per stage (`#13547`, this branch's own earlier merge: `sites` 1327→1815, `files_scanned` 309→314 over an unchanged tree). Both evidence sources are therefore required: `git ls-tree` on the COMMITTED tree and the tool's own reading must agree, and a `--check` run against an unresolved index is not a measurement at all. ⛔ Resolve the index FIRST, then measure. That separable-contribution reading is measured, not assumed: `--check` reported exactly ONE drift (`files_scanned`) and the tool's own output on the merged tree gave `sites` 1327, `files` 102, `non_cypher_door_calls` 266, `ast_door_calls` 1593, `partial` 321 — every one of them the pin AT THAT BASE — ⛔ not "the pin below": `non_cypher_door_calls` moved 266→267 and `ast_door_calls` 1593→1594 after it (#14552's own cut records the move), so the live pins are NOT these. The RENDERED document's Appendix A (`--render`) is `--markdown`'s own output under the same heading at THIS merged tree — there are no appendix ROWS in this source, which is the point of the split — the `## Appendix A` heading and the note under it ARE this source's prose, and that note is graded (`test_the_source_does_not_end_on_an_appendix_heading_with_nothing_visible`), so deleting them removes the heading from `--render`'s output and reds `test_the_doc_appendix_is_the_tools_own_output` — and `tests/test_13098_cypher_inventory.py::test_the_doc_appendix_is_the_tools_own_output` pins exactly that.

**The cut this PR (#14232, `fix/14232-ingest-ack-async`) makes — TWO new statement sites, both `plain` WRITEs, and nothing else moves.** Re-cut at this PR-level merge with `origin/main` `a7baa98d05` by RUNNING the tool on the merged tree, never by arithmetic on the markers. `tortoise/hosted_api.py::_write_capture_phase` is the phase write the ACK/complete split needs (`MATCH (s:Session {id:$sid}) SET s.capture_extraction_phase=$p, s.capture_extraction_phase_at=$at`) — a single indexed `SET` by session id, no traversal, no adjacency, no fulltext, no EP — and `_clear_capture_phase` is the phase retirement the RAISE arm of `_capture_tail_failed` needs (`MATCH (s:Session {id:$sid}) SET s.capture_extraction_phase=null, s.capture_extraction_phase_at=null`), without which a capture whose tail raised left every read surface publishing `extracting` with `outcome_known: false` for work nothing was doing. Both stay `graph-maintenance`, because they write graph state rather than a record row (`#13083`'s `record_only` shape is what would eventually move them). Measured on the merged tree against `origin/main` `a7baa98d05`'s own reading (`1325` / `plain` `873`, write `284`) by running the same tool in a detached worktree there: `sites` 1325→**1327**, `plain` 873→**875** (read **589** unchanged, write 284→**286**), and `ast_door_calls` 1587→**1589** (= 1327 + the unchanged 262 non-Cypher calls). `unresolved` **105**, `candidates` **589**, `partial` **321**, `files` **102**, `files_scanned` **308**, `adjacency` **293**, `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2** and `non_cypher_door_calls` **262** are ALL unchanged — no existing statement was removed, re-classified or re-shaped, and neither new site is a candidate (the migration metric §0 is about does not move). §1's `rg` reconciliation moves with exactly the two new door calls and the two new `MATCH (`: door **1,641 / 111**→**1,643 / 111** whole-text, bare **1,649 / 112**, on call lines **1,587**→**1,589**, verb **2,379 / 149**→**2,381 / 149**; the line-based forms are re-measured there and read 2,095 / 2,368 / 2,097 / 2,371. Appendix A is regenerated with `--markdown` at this merged tree: it gains these two rows, and every `tortoise/hosted_api.py` row after them is re-derived rather than carried, because this branch also moves ~1 100 lines of that file.
**The two earlier re-cuts of this same cut are HISTORY, kept and not re-stated as the table's numbers.** Each was taken on its own tree as the site landed — `_write_capture_phase` first (`sites` 1324→1325, `plain` 872→873, write 284→285, at `origin/main` `5e83c2a2f6`), then `_clear_capture_phase` on the round-3 review fix (1325→1326, write 285→286) — and both typed `files_scanned` **306**, which is that base's figure and not this head's (**308**: `main` added two scanned `.py` files between those bases and this merge, and this branch adds none). ⛔ The pair is NOT added to the merged base's `1325`: that would double-count main's `_endpoint_kind_map` read (`candidates` 588→589, `plain` read 588→589, `partial` 320→321 — main's, measured at `a7baa98d05` and already inside its `1325`), which is exactly the arithmetic-across-parents this section forbids. The figures above are `--json` readings of the tree that ships — ⛔ there is no `--repin` in THIS module (that verb belongs to `tools/sdk_privatise.py`, a different instrument): re-pinning here is a hand edit of this source's pins followed by `--check`.
**The cut this branch (`chore/14263-pack-business-logic`, PR #14284) makes — ONE `plain` READ, ONE scanned file that carries no statement, and every other shape pin unchanged — re-cut by RUNNING the tool on the merged tree, never by arithmetic on the markers.** The branch adds one Cypher statement, `tortoise/sdk.py::_endpoint_kind_map`'s label-anchored endpoint sweep (`MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id, labels(n)`), which is a `plain` **read** and a `candidate:SQL-shaped` lookup — §4 row 2's shape — so `sites` 1324→**1325**, `plain` 872→**873** (read 588→**589**, write **284** unchanged), `candidates` 588→**589**, `partial` 320→**321** (the label is interpolated, the `???` marker's class) and `ast_door_calls` 1586→**1587** (= 1325 + the unchanged 262 non-Cypher calls). `files_scanned` 307→**308**: `tortoise/relation_guards.py` (the verdict module — a pure function over the pack registry, issuing no Cypher and importing no store client) is product surface and the census SCANS it, which is the same class of move `#14222`'s `projection_worker.py` made; it carries no site, so `files` stays **102**. `unresolved` **105**, `adjacency` **293**, `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2** and `non_cypher_door_calls` **262** are ALL unchanged — nothing here is a candidate for the record store beyond the one read, which is what §0's metric is about. §1's `rg` reconciliation moves by exactly that call and that file: door **1,640 / 111**→**1,641 / 111** whole-text, bare **1,646 / 112**→**1,647 / 112**, and the `-i` verb figure **2,377 / 149**→**2,379 / 149** — ⛔ `+2` and only ONE of them is a statement: the other is the docstring inside `_endpoint_kind_map` that QUOTES the bare `MATCH (n` form it deliberately does not issue, which is precisely the upper-bound class §1 names for this predicate. `--all-surface` is re-derived in the §1 table above (**9,219 / 855 / 2,551** on the merged tree against **9,211 / 854 / 2,549** measured in a detached worktree at `38f2ab7fc594`), and Appendix A is regenerated with `--markdown` at this merged tree. ⚠️ The merged base is `origin/main` **`38f2ab7fc594`** — eleven commits ahead of the `0467ba329d7` the `#14222` cut below names — so the pins here are the merged tree's, re-derived by `--check` (`25 pinned counts match`), not `main`'s at any earlier sha. ⛔ The paragraphs BELOW describe earlier cuts against THEIR OWN bases and are NOT re-cut, which is this section's stated convention.
**The cut this PR (#14344, `fix/14344-expansion`) makes — ONE scanned file that carries NO statement, so exactly one number moves.** `tortoise/expansion_merge.py` is the merge rule shared by the entity/fact key expansion's two additive passes (`fuse_expansion_pass`, a documented call onto `search_engine.rrf_fusion`). It is product surface and the census SCANS it, so `files_scanned` 311→**312** — and **313** at the merge tree this paragraph was cut at, because `main` moved the same operand once more while this branch was in flight (below), so ⛔ the figure for the SHIPPING tree is not typed here: the closing re-cut in this paragraph carries it, and it is a different number. It issues no Cypher and imports no store client — it orders two already-retrieved id lists — so NO other operand moves: `sites` **1327**, `files` **102**, `unresolved` **105**, `candidates` **589**, `partial` **321**, `ast_door_calls` **1593** and every shape pin are unchanged, and no Appendix A row is added. ⛔ These are THAT MERGE's figures, re-cut by RUNNING the tool at the merge with `origin/main` (`--json` → `files_scanned` **313**, `sites` **1327**, `ast_door_calls` **1593**), never by arithmetic on the markers — the pin read **308** before this PR and `main` has taken it to **312** with its own scanned `.py` files while this branch was in flight (`origin/main` `953c299c9b1f`, which `git ls-tree` confirms: **312** there against **313** here), so the ONE operand THIS cut moves on the shipping tree is `files_scanned`, and `main`'s own step (`#14423`'s `tortoise/drain_claim.py`, the move the `#14423` paragraph above records on ITS base) is already inside that 312. ⚠️ The prose in this block that says 311→**312** is this cut's OWN step and stays true as written: the population at that base was 313 = `main`'s 312 + this branch's one new file, and the two moves have different owners, which is why they are stated apart rather than added into one figure. The `sites`/`plain` movement beside it belongs to the `#14232` and capacity-notice rows below. Re-derived by the same predicates at that head: door **1,647 / 112** whole-text, bare **1,653 / 113** — that head's own zero-residual reconciliation, which §1 printed there (`1,647 − 54 = 1,593 = 1327 + 266`). ⛔ The VERB figures are NOT repeated in this paragraph: it used to carry the `#14232` cut's own pair and call the line-based half "§1's own figure", and both halves were false on this tree — §1's verb row, which is the pinned one, is the only place those numbers belong, and the copy here had drifted from it while misattributing the `#14232` cut's line-based figure to §1 (`#14597` review, P3-2). ⛔ The module sits in its OWN file rather than inside `search_engine.py` precisely because that module's line numbers are pinned by cite gates (`tests/test_12184_shifted_cites.py`); the census is the one pin a new file therefore moves, and it is re-cut here WITH the file, not after it. ⛔ **RE-CUT AT THIS MERGE with `origin/main` `e627ca893` — `files_scanned` reads `314` and NO OTHER PIN MOVED, because the two contributions are SEPARABLE and are stated apart rather than summed:** `main` went **312 → 313** on its own (`#14415`'s `tortoise/batch_ingest.py`, a scanned product module whose fifteen Cypher statements go through an INJECTED callable, so it moves the population and no site) and this branch adds exactly ONE file of its own (`tortoise/expansion_merge.py`, which issues no door call) — measured on the trees, not differenced: `git ls-tree` reads **313** on both `origin/main` and this branch's pre-merge head, and **314** on the union. §1's reconciliation moved only in its VERB figures, and that movement is `main`'s: this branch contributes **0** occurrences of either predicate (`git diff -U0 b665cbd6198 6e616a16c320 -- tortoise/ | grep '^+' | grep -ciE '\b(MATCH|MERGE)\s*\('` prints **0**, and the door form prints **0** too), so the door predicate stays **1,647 / 112**. ⛔ The index was RESOLVED before measuring, as the paragraph above requires: over an unmerged index `surface_files()` double-counts a conflicted path, and the two `.py` paths that conflicted here (`tools/sdk_privatise.py`, `tests/test_sdk_privatise_sweep.py`) are outside this census's `tortoise/` prefix, so the reading is the committed tree's. Appendix A is regenerated with `--markdown` at THIS merged tree; `--check` prints `25 pinned counts match` on it. ⛔ **RE-CUT AT THIS MERGE with `origin/main` `a29b5f24ce95` — the door predicate moved and NO OTHER PIN DID:** §1 now reads door **1,648 / 112** whole-text (bare `rg` over `tortoise/` **1,654 / 113**) and its zero-residual reconciliation is `1,648 − 54 = 1,594 = 1327 + 267`, because `main`'s advance added ONE **non-Cypher** door call — so `non_cypher_door_calls` 266→**267** and `ast_door_calls` 1593→**1594**, while `sites` **1327**, `files` **102**, `candidates` **589**, `partial` **321** and every shape pin stayed put; `files_scanned` was already **314** here. Measured by running `cypher_inventory.py --json`/`--check` and the `rg` predicates on the merged tree, never by arithmetic on the markers.

**The re-cut `#14269` (`fix/main-14224-repair`) made — carried into this branch by the merge of that branch (`b49729383d`), so it is NOT "this PR's" cut: at this head it is byte-identical to `main`'s own, and the ⛔ note at the end of this paragraph is the re-measurement that says so — NO operand moves, and 378 `file:line` rows are re-derived anyway.** `--check` is green here (**25 pinned counts match**): no statement was added, removed, re-classified or re-shaped by that cut, so **at ITS base** `sites` **1324**, `files` **102**, `files_scanned` **306**, `unresolved` **105**, `non_cypher_door_calls` **262** and every shape pin were unchanged — ⛔ and `files_scanned` is the ONE operand that has moved since: the `#14222` row below is the mover that takes it 306 -> **307** at THAT cut's base, so the list above records its own base and not the head you are reading — ⛔ and NO figure for this head is typed here, deliberately: the live pin is §0's, and a copy of it beside `--check is green here` goes self-refuting at the next landfall, which is what the `307` this sentence used to call "THIS head's figure" had done by the time the next two landed. What moved is only what the pins cannot see: `main`'s `#14260` (`f0e1ceb629`, `18:36:27`) inserted **22** lines into `tortoise/sdk.py` above 378 of its 386 statement sites (one hunk at `@@ -5713,8 +5713,29 @@`, so the EIGHT sites above it — `:3132`, `:3474`, `:3738`, `:4049`, `:4066`, `:4399`, `:4423`, `:5111` — did not move) and did not re-cut this appendix — while **eleven seconds earlier** `#14262` (`8e4ffedc2e`, `18:36:16`) HAD re-cut it, so the second landing rotted the first's table. ⛔ `main` at `70fbd1a27d` is RED on `tests/test_13098_cypher_inventory.py::test_the_doc_appendix_is_the_tools_own_output` (`rows: doc=1326 tool=1326; 378 row(s) differ`), and every row of that difference is `tortoise/sdk.py`: this re-cut is `--markdown`'s own output at this tree — **378 rows re-derived, 378 insertions / 378 deletions in Appendix A** (`git diff --numstat origin/main...HEAD -- docs/architecture/CYPHER-INVENTORY.md` printed **`381 379`** at the head this paragraph was written for, when `origin/main` was `70fbd1a27d` — Appendix A's 378/378 plus the three non-Appendix lines measured then: this paragraph's two, and the `@@ -66,7 +66,7 @@` re-anchor of §1's `--all-surface` row. ⛔ Two earlier revisions of this clause typed a CURRENT-head pair — `380 378` when the §1 line was still missing from it, and `3 1` when the `#14012` line below was still this branch's rewrite — and each was true at its own head and false at the next; that is this paragraph's own rule, re-TAKE never carry, being applied to the sentence that states it). ⛔ **NO figure is typed for this head's diff, deliberately**: a numstat is head-bound and rots exactly as those two did, so reproduce it at the head you merge: render the base and the head (`--render /tmp/head.md` here) and diff the two Appendix A tables. ⛔ **AT A PRE-SPLIT BASE `--render` DOES NOT EXIST** — the verb arrives with this change — so take the base's table with the verb that base has. ⛔ **AND MATCH THE UNIT, or the diff lies by construction:** `--markdown` prints only the TABLE while `--render` writes the DOCUMENT, so diffing those two operands verbatim reports EVERY LINE OF THE SOURCE'S PROSE as a spurious deletion before a single row is compared (⛔ no count is typed here — it is the source's own length, and a typed one rots at the next prose edit). Slice Appendix A's TABLE out of this head's document — from the `| file:line |` header ROW, ⛔ NOT from the heading, which brings its own line and the blank under it and so opens the diff with spurious deletions before the first row (no count is typed: the anchor is the instruction, and a typed one is the rot this paragraph exists to remove) — and diff that against the base's `--markdown` table — or use `git show <base>:docs/architecture/CYPHER-INVENTORY.md`, which is a whole DOCUMENT and therefore diffs 1:1 against `--render`'s output. The `--render /tmp/base.md` spelling fails at such a base with `unrecognized arguments`, which is why the base-side verb is named rather than assumed. ⛔ This sentence used to send the reader to `git diff --numstat origin/main HEAD -- docs/architecture/CYPHER-INVENTORY.md`, and after #13098's split that command is wrong in BOTH directions: on `main` as it stands the path is still TRACKED, so at any branch head before this split lands it prints a whole-file DELETION (`0` added, every line of the base removed — ⛔ the removed count is the BASE's line total, so no number is typed here) and a reader takes that for "the appendix was emptied"; once the split has landed the path is gitignored and absent from BOTH trees, so the same command prints NOTHING and reads as "no Appendix change" whatever moved. Two opposite false passes in prose, which is the class this file exists to refuse —  render both trees and diff THOSE artifacts instead. At THAT one — a reading taken when the path was still tracked on BOTH sides, which is exactly why the numstat above could answer it then and cannot now — `main`'s own `#14258` (`fa4d1c8065`, `379`/`379` — Appendix A's `378`/`378` plus `1`/`1` on §1's `--all-surface` row) and the `#14012` line's re-cut to `main`'s bytes have both left the diff, and what remains is this paragraph and the blank line that ends it — no §1 hunk and no separate rewrite. ⛔ WHICH commit removed each: `main`'s own `8fa0662249` (`#14222`) made the same correction to that `#14012` line — at `fa4d1c8065` (`#14258`) it still read `2,376 / 149` and `2,435`, and `8fa0662249` reads `2,377 / 149` and `2,436`, byte-identical to this branch's paragraph — so that hunk left the diff by `main`'s bytes and not by a rewrite here, and `#14258`'s re-cut of Appendix A is what left no Appendix hunk. Measured against `origin/main` `588cf7aeb61f`. The red it records was real at `70fbd1a27d` and is repaired on `main` too — which repairs `main`'s red as well. ⚠️ **The twelve `search_engine.py` rows that were ALSO stale on this PR's previous head (`38c7001725`, where they read `annotate_ep_batch` at `:6141` and `subject_binding_available` at `:7217`) are ALREADY correct here** — `#14262`'s re-cut fixed them (`:6233` and `:7598`, the addresses this head carries) and this branch adopted that on the rebase onto `70fbd1a27d`, so no second edit was owed for them. The lesson is the one the pins keep teaching: two landings eleven seconds apart still owe two re-cuts, and only the byte comparison can say so.

**The cut this PR (#14222, `fix/14185-projection-worker`) makes — ONE scanned file that carries NO statement, so exactly one number moves.** `tortoise/projection_worker.py` (#14185's record-fold loop: an in-memory queue and a daemon thread in front of the caller's own `project` callable) is product surface and the census SCANS it, so `files_scanned` 306→**307**. It issues no Cypher and imports no store client — it chooses *when* a fold runs and never *what* it does, every statement still coming from `record_projection.replay` through the caller — which is why `files` stays **102**, `sites` **1324**, `unresolved` **105**, `candidates` **588** and every shape pin are unchanged, and why no Appendix A row is added. **This branch was RED here before it touched the pin** — the file landed with the earlier commits on this same branch and the pin was not re-cut with it, which is what `differential` reported: `DRIFT files_scanned: doc=306 tool=307`. The row-by-row re-derivation §1 asks for does not move either: the new module carries neither a door CALL nor a `MATCH`/`MERGE`, so the `rg` reconciliation stands at door **1,640 / 111** and bare **1,646 / 112**. ⚠️ The verb figure is **2,377 / 149** at this rebased head — it read **2,376** before `main`'s advance, which added one IN-LINE LOWERCASE occurrence (`#14277`'s `the cache split rides the same merge (see ...)` prose line). A case-insensitive count moves with it and a case-sensitive one does not, which is why §1's `2,091` halves are unchanged while its `-i` halves (and this block's own line above) moved by one. The `#14012` paragraph below is re-cut to the same **2,377** in this same diff, because it too describes this tree. ⛔ The paragraphs BELOW it are NOT re-cut and must not be: they describe earlier cuts against THEIR OWN bases (`2,365 / 147`, `2,353 / 146`, `2,346 / 145`, `2,343 / 144`, `2,338 / 144`), which is this section's stated convention — they are history, not the table. A reader who "finishes" that re-cut would overwrite correct per-base measurements with this head's number.

**The cut this PR (#14012, `feat/14012-pin-and-outside-view`) makes — SIX new statement sites in TWO new product files — two `plain` READS (what is outside), two `plain` WRITES (the pin declaration and its removal) and two `unresolved` — re-cut by RUNNING the tool on the tree merged with `origin/main` `05d218fcaf`, never by arithmetic on the markers.** The two modules are `tortoise/outside_view.py` (the view built from the projection's own state: which nodes are outside the graph, and what they looked like) and `tortoise/resident_pin.py` (the bounded pin: cap, degree ceiling, closure unit), and between them they issue six statements, measured per file by the census's own parser: `outside_view.py` **3**, `resident_pin.py` **3**. Each is a lookup, a listing, or a helper that hands the door a parameter — no traversal, no adjacency, no fulltext, no EP — so `sites` 1318→**1324**, `plain` 868→**872** (read 586→**588**, write 282→**284**), `candidates` 586→**588**, `files` 100→**102**, `files_scanned` 304→**306**, and `ast_door_calls` 1580→**1586** (= 1324 + the unchanged 262 non-Cypher calls). `adjacency` **293**, `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2** and `non_cypher_door_calls` **262** are unchanged. ⚠️ **`unresolved` 103→105 and `partial` 318→320 move WITH the sites, and the two moves have DIFFERENT causes — say them apart, because an earlier revision of this paragraph attributed both to one mechanism and the census prints the opposite.** The two **`unresolved`** rows are the two `_rows(graph, statement, params)` HELPERS (`outside_view.py:239`, `resident_pin.py:507`) — the whole statement is a parameter, so the static reader cannot fold it and it lands in the documented **over-report** arm, with `shape_unresolved` / `shape_unresolved_unresolved`. The two **`partial`** rows are the two `plain` READS (`outside_view.py:284` `resident_keys`, `:298` `resident_count`), whose statement carries a `{}` for the label / key property: the literal halves keep the shape and the `???` marker is what `partial` counts. ⛔ The two `unresolved` sites are NOT migration candidates and the number §0 calls the finding does not move for them: an unresolvable site is never a candidate, which is why `plain` moved by 4 while `sites` moved by 6. ⛔ **And the row count is a bound on DOOR CALLS, not on statements**: `resident_pin` funnels **three** statements through its `_rows` helper and `outside_view` **three** record statements through its own beside two graph reads it issues directly (`_rows(cur, …)` at `:531` / `:533` / `:616`; `_rows(` at `resident_pin.py:518` / `:597` / `:857` — counted at the call sites, because an earlier cut of this paragraph said *five*, which no reading supports), so six rows is what the census can SEE, not everything these modules issue — which is exactly what the `unresolved` arm is for, and why no `file:line` row may be read as "this module issues this many statements". §1's `rg` reconciliation moves with exactly these six door calls and two files: door **1,640 / 111** whole-text, bare **1,646 / 112** (the 6 extra occurrences live in the one `tortoise/test_*.py`), verb **2,377 / 149**; the line-based `rg` forms are re-measured in §1 and read 2,091 / 2,093 / 2,436, all of which moved with the six `MATCH`-bearing statements. Appendix A is regenerated with `--markdown` at this merged tree — it gains these six rows and every existing row is re-derived rather than carried, because this branch also edits `tortoise/cache_evictor.py` and `tortoise/outside_view.py` bodies whose line numbers shift the rows after them.
**The cut this PR (#14068, `fix/12943-cache-projection-residual`) makes — one non-Cypher door call and two scanned files, with no new statement site — re-cut by RUNNING the tool on the tree merged with `origin/main` `32441c280d0`.** `tortoise/cache_graph.py` declares a tenant's cache graph by reading the registry through `get_control_plane().query("graphs")`, which the census folds to `non_cypher_door_calls` (the resolved statement is the table name `"graphs"`, which carries no Cypher clause — §1's non-Cypher arm, not the `unresolved` over-report arm), so `non_cypher_door_calls` 262→**263** and `ast_door_calls` 1580→**1581** (= 1318 + 263). `sites` **1318**, `unresolved` **103**, `files` **100**, `plain` **868** / `candidates` **586** / `partial` **318** and every other shape are unchanged: no Cypher statement was added, removed, re-classified or re-shaped, so the migration metric §0 is about does not move, and no Appendix A row changed beyond its `file:line`: the main-move shifted **374** of the 1,318 rows (0 differ in anything else, order preserved) and the review-fix commits that followed moved **11** more, so the table is regenerated with `--markdown` at this tree. ⚠️ **Re-measured a third time at the merge with `origin/main` `ad79129cb5`**: `main`'s four intervening commits moved **4** more rows and all four are `file:line` only — `tortoise/cache_evictor.py:504/514` → `:669/689` and `tortoise/fallback_snapshot.py:577/588` → `:700/711`, both from `#14067`'s eviction-path change — so the table is regenerated again here rather than carried from either head. §1's `rg` reconciliation moves by exactly the one door-call occurrence and the one file: door **1,635 / 109** whole-text, and verb **2,365 / 147** unchanged (the new call is not a `MATCH`/`MERGE`). ⚠️ **The bare figure in §1 is corrected here, and it was already two low before this cut**: the one `tortoise/test_*.py` in the tree carries exactly **6** door-pattern occurrences, so bare `tortoise/` is 1,635 + 6 = **1,641 / 110** — the previous `1,638 / 109` did not reconcile with the “6 extra occurrences” sentence beside it. ⛔ **`files_scanned` was already RED on `main` before this branch touched it** — the pin said **302** while the tool reported **303**, because `tortoise/usage_signal.py` (`#14065`) landed as a scanned file carrying no door call and the pin was not re-cut with it; `--check` at `origin/main` `32441c280d0` reports `DRIFT files_scanned: doc=302 tool=303`. This cut re-derives the pin from the merged tree, so it repairs `main`'s red as well: **304** = 303 + `tortoise/cache_graph.py`.
**A fifth re-cut, by this lane's merge fix — ONE non-Cypher door call FEWER, and no statement site moved.** The three record verbs (`record-reconcile`, `record-restore`, `record-serve`) now share ONE connection construction (`tortoise/__main__.py::_connect_record`), because passing `options=…` to `connect()` REPLACES the DSN's own `options` — and that is where the record's application role rides (`options=-c role=tortoise_record_app`), which is why the verbs answered "record is unreadable (RecordProjectionError)" on `test-record-postgres` for a DSN that worked everywhere else (#9862's finding, re-found by #14068's armed legs). Unifying the construction removed the serve verb's Python-level `cursor().execute("SELECT set_config('statement_timeout', …)")`, which the census folds to `non_cypher_door_calls` (the resolved statement is SQL, not Cypher): `non_cypher_door_calls` 263→**262** and `ast_door_calls` 1581→**1580** (= 1318 + 262). `sites` **1318**, `unresolved` **103**, `candidates` **586**, `files` **100**, `files_scanned` **304** and every shape are unchanged — the removed call never was a statement site, so no Appendix A ROW changed for it; the surviving `tortoise/__main__.py` rows moved with the helper's insertion, and the table is regenerated at this tree with `--markdown`. §1's `rg` reconciliation moves by exactly that one occurrence: door **1,634 / 109** whole-text, **1,580** on call lines, verb **2,365 / 147** unchanged (the removed line carried no `MATCH`/`MERGE`).
**The cut this PR (#14011, `feat/14011-usage-signal`) makes — a file that carries NO statement, which is why exactly one number moves.** `tortoise/usage_signal.py` (the window-local per-node usage counter that `SEARCH-ARCHITECTURE.md` §7 requires as its own artifact) is product surface and the census SCANS it, so `files_scanned` 302→**303** — the same class of move `state_intent.py` made in the #13557 row below (a scanned file carrying nothing). `files` stays **100** (it counts files that CARRY a site, and this one carries none: the module issues no Cypher and imports no store client, which its own test pins), `sites` **1318**, `unresolved` **103**, `non_cypher_door_calls` **262**, `ast_door_calls` **1580**, `partial` **318** and every shape pin are unchanged — no Cypher statement was added, removed, re-classified or re-shaped, so the migration metric §0 is about does not move. §1's `rg` reconciliation is also unchanged (door **1,634 / 108** whole-text, bare **1,638 / 109**, verb **2,365 / 147**): the new file carries neither a `MATCH`/`MERGE` nor a door CALL. Appendix A gains no row for this file either — it lists SITES, and this file contributes none — **but its existing rows are re-derived in this same diff**: `tortoise/sdk.py`'s insertions (`#14065`, merged WITHOUT a census re-cut, so `main`'s rows carry the pre-insertion `file:line`) shift the line number of every site after them, and this PR re-cuts them at this head (363 `tortoise/sdk.py` rows move on each side; e.g. `sdk.py:17949` → `18003`). ⚠️ Five further rows move for a cause that is NOT `sdk.py`'s insertions: `main` grew the files they cite — `tortoise/cache_evictor.py` ×2 (`504`→`669`, `514`→`689`), `tortoise/fallback_snapshot.py` ×2, `tortoise/monitoring.py` ×1 — so this PR re-cuts those too, and none of those three files is touched by this PR. ⛔ Read the two halves as one fact: **no ROW is added or removed by this file, and the ROW SET is not stable while `sdk.py` grows** — which is why `--markdown` output, not arithmetic on the old table, is what `tests/test_13098_cypher_inventory.py` grades.

**The cut this PR (#14002, `feat/14002-record-only-journal`) makes — one non-Cypher door call AND one unresolved site, both from the read-side classifier — re-cut by RUNNING the tool on the tree merged with `origin/main` `a296e6741e`, not by arithmetic on the markers.** `record_projection._journal_is_export` asks the RECORD whether it owns a graph's ordinal with `cursor.execute(CURSOR_PRESENCE_SQL, …)` — a statement named by a module constant, exactly the shape the census folds to `non_cypher_door_calls` — and its savepoint bookkeeping (the transaction-hygiene fix for review cycle 4, P2) issues `cursor.execute(statement)` from a helper whose SQL is a PARAMETER, which lands in the documented **over-report** arm (`unresolved`). So `sites` 1317→**1318**, `unresolved` 102→**103** with `shape_unresolved` and `shape_unresolved_unresolved` (`unresolved` was already 102 at this branch's previous head — the review cycle that added the presence read did not re-cut it, which is the drift `--check` reported on the `differential` job: `doc=1578 tool=1579` / `doc=261 tool=262`), `non_cypher_door_calls` 261→**262** (`record_projection.py` already carries sites, so `files` **100** and `files_scanned` **302** do not move), and `ast_door_calls` 1578→**1580** (= 1318 + 262). `plain` **868** / `candidates` **586** / `partial` **318** and every other shape are unchanged — no Cypher statement was added, removed, re-classified or re-shaped, which is why the migration metric §0 is about does not move. §1's `rg` reconciliation moves with the same two lines: door **1,634 / 108** whole-text, bare **1,638 / 109**, verb **2,365 / 147** unchanged (neither line carries a `MATCH`/`MERGE`). Appendix A is regenerated with `--markdown` at this tree.

**The cut this PR (#13906, `feat/13906-vector-move`) makes — one site, and it is a RE-CLASSIFICATION rather than a new query — re-cut at `origin/main` `ef1d6f7561` after the rebase.** The parity work moved `vector_search`'s kNN `SELECT` out of the function body into `tortoise/record_vector.py::knn_statement`, because the harness that EXPLAINs that read must plan the **same string** the read runs (the reviewed defect: an instrument that re-spells the SELECT can only prove something about its own spelling). The door call did not move and no statement was added — but the census's static resolver no longer follows it: the argument is now a value returned by another function, so the site lands in the documented **over-report** arm (`unresolved`) instead of the `SQL_VETO` arm that used to fold it to `non_cypher_door_calls`. The two operands therefore move by ONE in OPPOSITE directions and the reconciliation cannot lose or gain a call: `sites` 1316→**1317**, `unresolved` 101→**102** (the `shape_unresolved` and `shape_unresolved_unresolved` pins with it), `non_cypher_door_calls` 262→**261**, `files` 99→**100** (`record_vector.py` is the file that starts CARRYING a site); `ast_door_calls` **1578** (= 1317 + 261) and `files_scanned` **302** are unchanged, as are `plain` **868** / `candidates` **586** (which is why the migration metric §0 is about does not move: an `unresolved` site is never a candidate), `adjacency`, `ep`, `ddl`, `traversal`, `fulltext` and `partial` **318**. §1's `rg` reconciliation is unchanged at this tree (door **1,632 / 108** whole-text, verb **2,365 / 147**, bare **1,638 / 109**) because no door CALL line was added or removed — only the text it is handed. ⚠️ **This paragraph was re-cut TWICE**: the branch merged `origin/main` twice while it ran, and a rebase onto `ef1d6f7561` moved every Appendix A `file:line` row again — so the numbers above were derived by RUNNING the tool at the tree being merged, never carried from the branch head, and each earlier value (1325 / 102 / 110 / 261 / 1586 at the pre-rebase head) was this same cut against an earlier base. ⚠️ The paragraphs below describe earlier cuts against their own bases, so no number in them is the table's any more; §0, §3 and the pins carry the newest cut above (now `#14222`'s).

**The cut at the `origin/main` integration that carries this PR's merge (`#13557`/`#13558` ×
`#13610` × `#12244`):** re-derived by RUNNING the tool on the merged tree, never by arithmetic on the
markers — and ⛔ **the merge IS the measurement**, because a `pull_request` job checks out the merge
commit and a pin green on each parent can be red on their union (§7's own first paragraph). `main`
brought two cuts this branch never measured, and this paragraph records both rather than losing them
in the conflict: **`#13610`**'s `FalkorProjection._label_vector_count` (base `0d5bb6506f`) — one
`plain` read and, separately, one non-Cypher door call — and **`#12244`** (`1b1d108ca423`) — the
shared collapse behind `hosted_api._execute_commit_writes`, whose holder read and dangling-pointer
existence read are `plain` reads and whose edge write by entity is an `adjacency` write. With this
branch's own `commitments.py` site, from the common base `1319`:
`sites` **1316** = 1319 + 1 (`#13610`) + 3 (`#12244`) + 1 (this PR) − 8 (see below);
`plain` **868** (read **586**, write **282**) = 865 + 1 + 2;
`adjacency` **293** (read **192**, write **101**) = 292 + 1;
`unresolved` **101** = 108 + 1 − 8 (see below) — this PR's concatenated statement, the only
`unresolved` any of the two cuts adds;
`non_cypher_door_calls` **262** = 261 + 1 (`#13610`'s method is a door call AND a statement site,
which is why the two operands move together);
`partial` **318** = 315 + 1 + 2; `ast_door_calls` **1578** = 1316 + 262;
`files` **99** = 100 + 1 (`commitments.py`) − 2 (see below);
`files_scanned` **302** = 300 + 2 (`commitments.py`, plus `state_intent.py` which carries none).

⛔ **THE −8 IS NOT LOST COVERAGE — it is eight census FALSE POSITIVES that `#12901` removed.** The
door predicate matches `.<door>(` by NAME, and the SDK's own public wrapper `sdk.query(kind=…)`
answers to it while passing no statement at all (its `kind=` keyword is not one of the statement
carriers, so every one of these landed in `unresolved`). `#12901`'s final batch privatised that
wrapper (`sdk._query`), so the matcher no longer recognises it: 3 sites in `sdk.py`
(`self._query(kind=…)`), 4 in `tortoise_client.py` and 1 in `session_continuity.py`, and the latter
two files stop carrying any site at all (hence `files` 101 → 99). No Cypher statement left the
product — the true door sites are all still here, and the `unresolved` bucket is now 101 sites that
really do hand a door a statement this reader cannot follow.

§1's `rg` reconciliation is re-quoted from the tool at this tree (door **1,632 / 108** whole-text,
verb **2,365 / 147**, bare **1,638 / 109**), and the `--all-surface` row re-derived: **9,102 / 836**
across **2,507** scanned files. Appendix A is regenerated with `--markdown`, and `--check` prints
**`25 pinned counts match`**. ⚠️ The two paragraphs below describe each parent's cut against ITS OWN
base, so their numbers are relative and no longer the table's — the tables and pins carry THIS one.

**The cut for `#13557`/`#13558` (the reachable state reads):** `origin/fix/13128-occurrence-kind-spellings`
**`5f73f582a0`**, the read-layer PR this lane is deliberately based on (so it inherits that PR's changes
instead of colliding with them) — re-derived by RUNNING the tool on this tree, never by arithmetic on
the markers. The change adds **one** Cypher statement site and **no** non-Cypher door call:
`tortoise/commitments.py::build_cypher` is the live-commitment enumeration `#13557` needed, and it is
built by concatenation (the WHERE comes from `live._terminal_excluded` taken with ITS OWN defaults — the
exact De Morgan dual of the `live._terminal_expression` the ended read selects by; review round 1
removed a per-family vocabulary here, because a family seam on one side of a duality is how one record
ends up in both populations), so it lands as `unresolved` rather than `plain`. And it adds a
second scanned file that carries NO site (`tortoise/state_intent.py`, the question→population
detector), which is why `files_scanned` moves by two while `files` moves by one. So `sites`
1319→**1320**, `unresolved` 108→**109** (the `shape_unresolved` and
`shape_unresolved_unresolved` pins with it), `ast_door_calls` 1580→**1581**, `files` 100→**101**,
`files_scanned` 300→**302**; `plain` **865** (read **583**, write **282**), `candidates` **583**,
`non_cypher_door_calls` **261** and `partial` **315** are all unchanged — nothing here is a candidate
for the record store, which is the metric §0 is about. §1's `rg` reconciliation was re-measured at
that head (door **1,635 / 110** whole-text, verb **2,353 / 146**, bare **1,641 / 111**), and the
`--all-surface` row was re-derived rather than carried: **9,110 / 836** (2,425 files scanned), of which
exactly **3** sites and **2** carrying files are this lane's — enumerated, not inferred:
`tortoise/commitments.py` (the concatenated statement, `unresolved`),
`tests/test_13557_13558_reachable_reads.py` (the availability probe's `RETURN 1` read and the raw
legacy-row write the duality test needs). The rest of the move from the row's previous **9,082 / 827**
is drift this lane did not cause; the base with its three files absent is **9,107 / 834** (2,422
scanned). Appendix A is regenerated with `--markdown` here, so ⛔ **it moved far more than one row**.

**And the re-cut at this branch's merge with `origin/main` `9d25456544`:** the base this lane was
deliberately built on (`fix/13128-occurrence-kind-spellings`) landed as `#13604`'s squash commit
`18d406258f` while the lane ran, so the branch was integrated forward instead of being left to open a
PR that reverts `main`. **NO pin moved** — `--check` prints `25 pinned counts match` at both heads,
because `main`'s twenty commits insert no statement site — while **159 Appendix A rows** moved:
`main` inserts lines into `tortoise/mcp_server.py`, `tortoise/sdk.py` and `tortoise/tool_registry.py`
above existing sites, which shifts every `file:line` row beneath them while the counts hold. This is
the `file:line`-versus-SCALAR gap this section names, from yet another side — and Appendix A is
regenerated at the merged tree, not carried from the branch head.

⚠️ **AND THESE PINS ARE CUT AT A FEATURE BRANCH'S MERGE, NOT AT THE `main` IT WILL LAND ON, WHICH IS
WHY THE FINAL MERGE MUST RE-CUT THEM AGAIN IF `main` MOVES.** §7's rule above is that the pins are absolute counts of `tortoise/**` and move with the base:
`origin/main` is ahead of this lane's base, so the merge commit's census is not the one measured here,
and `--check` on the merge will report the difference. That is the documented procedure's step 1, not a
defect in this cut — but it is stated here rather than left for the merge to discover, because a pin
that reads green at a branch head and red at the merge is the failure this section exists to name.

**The cut this PR (#14552, `feat/14552-point-writers`) makes — ONE non-Cypher door call and NOT a
single Cypher statement — re-derived by RUNNING the tool at the tree merged with `origin/main`
`6a1190f5590`, never by arithmetic on the markers.** `tortoise/record_read.py::point_vector_keys` (the
per-id record ask the `:Point` write gate needed) issues
`cursor.execute(f"SELECT node_key FROM public.{POINT_TABLE} …")` — a statement built by an f-string,
which the census's static resolver folds to `non_cypher_door_calls` (`SQL_VETO`, the same arm
`#14002`'s presence read landed in). So `non_cypher_door_calls` 266→**267** and `ast_door_calls`
1593→**1594** (= `1327` classified + `267`), and ⛔ **every other pin is unchanged, because no graph
statement was added, removed, re-classified or re-shaped**: `sites` **1327**, `files` **102**,
`files_with_sites` **102**, `files_scanned` **313**, `partial` **321**, `unresolved` **105**,
`candidates` **589**, and every shape and shape-role pin — which is why the migration metric §0 is
about does not move.

⚠️ **Two things the counts do NOT show, stated rather than left to the reader.** (1) `record_read.py` carries NO statement site — it is not one of the 102 in Appendix A — and a
non-Cypher door call never becomes a site, so `files` and `files_with_sites` cannot move however many
door calls that file gains; that is why they are unmoved while the door-call pin is not. (2) Appendix A's ROW SET is
unchanged (1327 rows, none added, none removed), but **534 of them moved positionally** because this
PR edits, above sites those files carry, `tortoise/sdk.py` (**386** rows),
`tortoise/projection/__init__.py` (**93**), `tortoise/projection/entities.py` (**54**) and
`tortoise/record_vector.py` (**1**). ⛔ THE MECHANISM IS THE CUMULATIVE INSERTION ABOVE THE ROW, NOT
the file's net line delta — a row moves by the number of lines inserted above IT between
`6a1190f5590` and this head, so only the rows below every insertion move by the net delta. Measured
per file, and stated in full because §7's own paragraph 30 lines above says the same thing: sdk.py
**+40** for 384 of its 386 moved rows (**+31** for 2 that sit above a later insertion, **1** unmoved)
against a net **+40**; `projection/__init__.py` **+124** for 65 rows, **+55** for 20, **+54** for 8,
net **+124**; `entities.py` **+23** for all 54, net **+23**; `record_vector.py` **+8** for its 1, net
**+8** — 386 + 93 + 54 + 1 = **534**. ⛔ The checkable form is the RULE, not these buckets — and the command has to be one that
carries hunk POSITIONS: `git diff -U0 6a1190f5590 HEAD -- tortoise/<file> | grep '^@@'` gives each
hunk's `-a,b +c,d` pair, whose cumulative `+` total ABOVE a row is that row's shift (measured: this
reproduces 384/2/1 at +40/+31/+0 for `sdk.py`, and each of the other files' buckets
(`projection/__init__.py`'s three included)). ⚠️
`git diff --numstat 6a1190f5590 HEAD -- tortoise/` CANNOT answer it: it prints one `added deleted
path` line per FILE — so it confirms the four NETs (`+40`, `+124`, `+23`, `+8`) and says nothing
about where the insertions sit, which is exactly the distinction this paragraph exists to draw. The table is regenerated with `--markdown` at this tree and is byte-identical to the tool's output, which
`tests/test_13098_cypher_inventory.py::test_the_doc_appendix_is_the_tools_own_output` pins. (3) FOUR COUNT SURFACES BELOW §0 WERE ALREADY STALE AT THE MERGE BASE, and are re-cut to the
tool here because this PR is the cut that touches the file: §3's `plain` shape row read **872**
(read=588, write=284) against the tool's **875** (589/286) — a table that summed to 1324 against the
pinned `sites` 1327 — §2's blast-radius table listed `tortoise/sdk.py` at **386** (now 387) and
`tortoise/hosted_api.py` at **242** (now 244), and §4 — which derives its sizes from §3 — repeated
the pre-cut **588** twice and **284** once. None of the four is pinned by `--check`, which reads
only §0's scalars and the HTML-comment markers, so no arm had re-derived them since the cuts §7 below
records; they are fixed here rather than left as a contradiction a reader can compute without the
tool. (§1's `--all-surface` row is deliberately NOT in this set: it states the tree it was measured
at and moves on any test edit.) ⛔ The
`differential` job is the arm that caught this cut as missing: it reported
`DRIFT ast_door_calls: doc=1593 tool=1594` / `DRIFT non_cypher_door_calls: doc=266 tool=267` on the
pushed head, which is exactly the "a pin green at a branch head is red at the merge" case §7 names —
here the branch itself added the call.

**This PR's cut (#12244):** `origin/main` **`1b1d108ca423`**, forward-merged into
`fix/12244-merge-collapse` — re-derived by RUNNING the tool on the merged tree, never by arithmetic on
the markers. The change adds **three** Cypher statement sites and **no** non-Cypher door call, all in
`hosted_api._execute_commit_writes`' §6a `aboutObject` anchor and the shared collapse it now uses
(`entity_identity._collapse_resolved_holders`), which had to read its holders before attaching so that
a merged pair (one entity, two live rows) yields ONE edge:

* the holder read — `MATCH (o:Object) WHERE {space} RETURN o.id` — `plain` **read**,
  `candidate:SQL-shaped` (an id-list lookup, §4 row 2);
* the edge write by entity — `MATCH (p:Point {id:$pid}), (o:Object) WHERE o.id IN $ids
  MERGE (p)-[:aboutObject]->(o)` — `adjacency` **write**, `stays:graph-maintenance`;
* the existence read behind the collapse's dangling-pointer fallback —
  `MATCH (n:{label}) WHERE n.id IN $ids RETURN n.id` — `plain` **read**, `candidate:SQL-shaped`. It
  answers "does the id the hop returned still name a node of this label", because
  `follow_resolved_from` returns its target without proving it exists, and an id-keyed attach against
  a dead pointer writes nothing at all.

So `sites` 1320→**1323**, `plain` 866→**868** (read 584→**586**, write **282** unchanged), `adjacency`
292→**293** (read **192** unchanged, write 100→**101**), `candidates` 584→**586**, `partial`
316→**318**, and `ast_door_calls` 1582→**1585** (`1323` classified + the unchanged `262` non-Cypher
door calls). `files` **100**, `files_scanned` **300**, `unresolved` **108**, `non_cypher_door_calls`
**262** and every other shape are unchanged (all three sites live in files that already carry sites).

⚠️ **§1's reconciliation block was TWO BEHIND its own pins at that base, and this cut repairs it
by measurement rather than by arithmetic.** Re-running the tool's own predicate over
`origin/main` `1b1d108ca423` and over this tree gives **1,636 → 1,639** door occurrences; the block had
published `1,634` and `= 1,580 AST door calls` against pins that already said `1582` — the same
staleness, unmasked because the block's numbers were not pinned. The verb predicate reads **2,360
across 146 files** at this tree, and the tool run over that base prints `2,355` / `146` — the block it
carried published `2,351` / `145`, four occurrences and a file behind the tool on its OWN tree. The
tool is the authority for both, so both here are re-quoted from its output rather than corrected by
hand. Appendix A is regenerated with
`--markdown`, and `--check` prints **`25 pinned counts match`**.

**This PR's cut (#13610):** at base `0d5bb6506f`, re-derived by RUNNING the tool on this tree. The
change adds **one** Cypher statement site and **no** non-Cypher door call: `FalkorProjection.
_label_vector_count` (`tortoise/projection/__init__.py`) — the dense cutover's coverage denominator, a
`count(n)` over the label's vector-bearing nodes. It is a `plain` **read** candidate by this census's
classification, and it is a deliberate one: it is the cheap verification step of expand → backfill →
verify → contract (`#13610`), asked at most once per tenant per label per cache TTL, and the record
side of the same comparison is one `count(*)` on the table that already serves the label. So `sites`
1319→**1320**, `plain` 865→**866** (read 583→**584**, write **282** unchanged), `candidates`
583→**584**, `partial` 315→**316**, and the reconciliation's other operand moved by one as well —
`non_cypher_door_calls` 261→**262** and `ast_door_calls` 1580→**1582** — because the new method is a
door call as well as a statement site, which is what `--check` reports when the two are counted
together. `files` **100**, `files_scanned` **300**, `unresolved` **108** and every other shape are
unchanged (the method lives in a file that already carries sites). Appendix A is regenerated with
`--markdown`, and `--check` prints **`25 pinned counts match`**.

**This PR's cut:** `origin/main` **`9e9fc23276`**, forward-merged into
`feat/11609-p3-sdk-40` — re-derived by RUNNING the tool on the final merged tree, never by arithmetic
on the markers. This PR adds **five** Cypher statement sites and **no** non-Cypher door call, all of
them in the six tenancy methods #11609 P3 gave a `def` to (`tortoise/sdk.py`), each a read against the
control plane's own registry: `list_keys` (the `APIKey` row read), `revoke_key` (the owning-org read
that must happen BEFORE the write), `list_members` (`Membership` rows for the tenant), and
`_membership_remove` — which carries **two** sites, a read of the target's current role and the
`SET m.status='removed'` write. So `sites` 1314→**1319**, `plain` 860→**865** (read 579→**583**,
write 281→**282**), `candidates` 579→**583**, and `ast_door_calls` 1572→**1577**;
`non_cypher_door_calls` **258**, `unresolved` **108**, `partial` **315**, `files_scanned` **298** and
`files_with_sites` **100** are all unchanged (the six methods live in a file that already carries
sites). `main`'s five commits since this branch's base (`9e9fc23276` included) move **no** census
scalar — the drift `--check` reported before this regeneration was this PR's five sites and nothing
else. Appendix A is regenerated with `--markdown` at this merged tree, so ⛔ **it moved far more than
five rows**: the six methods are inserted around `tortoise/sdk.py:50151–51100`, so every `sdk.py` row
below them shifts — the same `file:line`-versus-SCALAR gap described above, from yet another side.
`--check` reports **`25 pinned counts match`**.

**This merge's base:** `origin/main` **`b64290529b`** (`#13466`), integrated here after the cut
above — re-derived by RUNNING the tool on the final merged tree, never by arithmetic on the
markers. **No Cypher-census SCALAR moved**: `sites` **1319**, `plain` **865** (read **583** /
write **282**), `candidates` **583**, `unresolved` **108**, `partial` **315**, `files_scanned`
**299** and `files_with_sites` **100** are unchanged, because the eleven tenancy methods sit in a
file that already carried sites. What DID move is the reconciliation's other operand: `main` adds
**one** non-Cypher door call, so `non_cypher_door_calls` 258→**259** and `ast_door_calls`
1577→**1578**. §1's `rg` reconciliation is re-measured at this tree — door **1,632 / 109**
whole-text, verb **2,338 / 144**, bare **1,638 / 110** — and `--check` prints **`25 pinned counts
match`**. Appendix A is regenerated with `--markdown` here, so ⛔ **it moved far more than one
row**: `main`'s `#13466` edits `tortoise/` above and below existing sites, which shifts every
`file:line` row beneath them while the COUNT holds — the `file:line`-versus-SCALAR gap this
section describes, from yet another side. ⚠️ The paragraph above says `non_cypher_door_calls`
stays 258; that was true of THIS PR's own diff at its cut and is no longer true of the merged
tree, which is why the number is re-cut here rather than carried.

**And a SECOND integration at the same cut:** the branch's own next commit, **`2454724a4b`**
(the actor rows reading the store auth reads; the graph scope walking claims), adds **193** net
lines to `tortoise/sdk.py` (`198` inserted, `5` removed) and **no** census statement site, so every
SCALAR above still holds — `--check` prints **`25 pinned counts match`** — while **173 Appendix A
rows** moved: **+19** for **87** of them, **+60** for `1`, **+97** for `4`, **+116** for `2` and
**+193** for **79**, because the insertions sit at five different depths and the shifts are
cumulative (`tortoise/sdk.py:40774` → **`40793`** is one of the `+19` rows). That is
the `file:line`-versus-SCALAR gap this section describes, from the fifth side: the pins were GREEN
over an index whose rows no longer resolve, and only re-running `--markdown` shows it. Appendix A
is therefore regenerated here a second time at the same head.

**And a THIRD integration:** `origin/main` **`549bad0c77`** (`#13331`/`#13345`, the live-write
chokepoint). **No Cypher-census SCALAR moved** again (`sites` **1319**, `plain` **865**, read
**583** / write **282**, `candidates` **583**, `unresolved` **108**, `partial` **315**,
`files_with_sites` **100**), and this time the OTHER operand moved by more than one: `main` adds
**two** non-Cypher door calls and **one** scanned file, so `non_cypher_door_calls` 259→**261**,
`ast_door_calls` 1578→**1580** and `files_scanned` 299→**300**. §1's `rg` reconciliation is
re-measured at this tree (door **1,634 / 109** whole-text, verb **2,338 / 144**, bare **1,640 /
110**), and Appendix A is regenerated with `--markdown`. `--check` prints **`25 pinned counts
match`**.

**This regeneration's base:** `origin/main` **`340d500491`** — the base this branch last merged
before the one it landed on, **`6264dc670c`**. `main` inserted nothing under `tortoise/` between those
two commits (`git diff --name-only 340d500491 6264dc670c -- tortoise/` → empty), so the census is
IDENTICAL at both trees: a fresh `--markdown` at either prints the same 1,313 rows. ⛔ The base is
named as a PAIR of commits and never as `… origin/main`: a sentence about the live remote tip is
false the moment the next PR lands — this one included, which is how the revision of this paragraph
that said `git diff --stat 340d500491 origin/main -- tortoise/` was empty went stale within minutes
of its own merge (`#13348`'s post-merge review). For the same reason **every row figure in this
section is bound to the commits it compares, never to "this tree"** — re-measure at the head you are
reading before quoting one.
**No census SCALAR moved**: `--check` reports **`25 pinned counts match`**, and §1's `rg`
reconciliation re-measured at the base it landed on reproduces it exactly (door **1,625 / 108**, verb
**2,343 / 144** whole-text, bare **1,631 / 109**), so every scalar below is the `9d13dc1bf7` cut's,
carried through unchanged. **Appendix A moved anyway — 226 of its 1,313 rows were stale**
(`340d500491`'s committed table against a fresh cut at `340d500491`'s OWN tree), across
three files, and **all 226 come from ONE commit**: `main`'s **`c51afee5a8`** (`#13392`), which
inserted lines above hundreds of statement sites. Each file's shift is one hunk, read off the
commit rather than inferred:

| file | stale rows | shift | the single hunk that moved them |
|---|---|---|---|
| `tortoise/hosted_api.py` | 220 | all **+22** | `@@ -14402,16 +14402,38 @@` (16 → 38 lines) |
| `tortoise/sdk.py` | 4 | all **+17** | `@@ -59275,9 +59275,26 @@` (9 → 26 lines) |
| `tortoise/cache_projection.py` | 2 | all **+3** | `@@ -719,9 +719,12 @@` (9 → 12 lines) |

Regenerated here with `uv run python tools/cypher_inventory.py --markdown` at this tree. That is the
`file:line`-versus-SCALAR gap this section describes, reached from the other side: the pins were
GREEN over the stale appendix, and only re-running the generator shows it.

**This PR's cut:** `origin/main` **`48585c94ff`**, forward-merged into `fix/13302-ended-and-how`
(PR #13416) — re-derived by RUNNING the tool on the final merged tree, never by arithmetic on the
markers. This PR adds **one** Cypher statement site and **no** non-Cypher door call:
`tortoise/ended.py` (#13302, the ended-scope read) carries `build_cypher`'s ONE enumeration statement,
whose f-string interpolation the resolver cannot fold, so the site classifies as `unresolved` — which
is why `unresolved` moves WITH `sites` while `plain`/`candidates` do not. On the merged tree: `sites`
1313→**1314**, `files_scanned` 297→**298**, `files_with_sites` 99→**100**, `unresolved` 107→**108**,
`ast_door_calls` 1571→**1572**, `non_cypher_door_calls` **258** (unchanged), `plain` **860** (read
**579** / write **281**, unchanged), `candidates` **579**, `partial` **315**. §1's `rg` reconciliation
re-measured here (door **1,626 / 109**, verb **2,346 / 145** whole-text, bare **1,632 / 110**), and
Appendix A is regenerated with `--markdown` — ⛔ **it moved far more than the one new row**, because
this branch's `tortoise/sdk.py` insertion (the `ended_scope` parameter and its refusal block, ~117
lines above the read) shifts every `sdk.py` row below it; that is the same `file:line`-versus-SCALAR
gap the paragraph above describes, from the third side. ⚠️ The paragraph above also says `main` has not
touched `tortoise/` since `340d500491`; that was true of ITS base, and `main`'s `48585c94ff` (`#13348`)
now does touch `tortoise/indexer/github_indexer.py` — measured, it moves **no** census scalar
(`non_cypher_door_calls` stays 258), so this cut's numbers are unaffected. `--check` reports **`25
pinned counts match`**.

**This re-cut's base:** `origin/main` **`ae54df166d`**, merged here — re-derived by RUNNING the tool
on the final merged tree, never by arithmetic on the markers. **No census SCALAR moved** (`--check`
reports **`25 pinned counts match`**), and **Appendix A moved by exactly ONE row**: this test's
appendix arm reddened on the merge over
`tortoise/monitoring.py:4670` → the tool measuring `4787` (**+117**). All of it comes from ONE commit,
`main`'s **`b8723c0f16`** (`#13430`), which added **132** lines to that file, **117** of them above the
single site (two hunks — `@@ -806,6 +806,89 @@` **+83** and `@@ -2816,6 +2899,40 @@` **+34** —
whose sum is the row's shift); the other **15** sit BELOW it, in two hunks (`@@ -7622,6 +7739,12 @@`
**+6**, `@@ -7832,6 +7955,15 @@` **+9**), and move nothing. ⚠️ The **`340d500491`**
"this regeneration's base" paragraph above says `main`
had touched `tortoise/` not at all since `340d500491`; that was true of ITS base, and `b8723c0f16`
now does — the `file:line`-versus-SCALAR gap this section describes, from a fourth side: every SCALAR
stayed green while the appendix had already rotted, because line numbers are only graded by the
byte-compare arm.

**And the SAME arm reddened a second time at merge,** when this branch integrated `origin/main`
**`8cc31bbb9e`**: one more row moved, `tortoise/monitoring.py:4787` → **`4806`** (**+19**), and again
**no census SCALAR moved** (`--check` reports **`25 pinned counts match`**). All of it comes from ONE
commit, `main`'s **`1afeab3763`** (`#13454`), which touched `tortoise/monitoring.py` `30 +/9 −` — net
**+21** lines, of which **19 are above the site** in three hunks (`@@ -818,7 +818,9 @@` **+2**,
`@@ -826,9 +828,24 @@` **+15**, `@@ -884,8 +901,10 @@` **+2**) and **2 are below** it
(`@@ -7742,9 +7761,11 @@` **+2**), which moves nothing.

**Cut by `#13447` (PR #13456), at the merge of `origin/main` `b2760e4fe8`:** `files_scanned`
298→**299**, and NOTHING else moves. The seam module `tortoise/derived_embedding.py` is a new
product-surface file, so the population grows by one, while it carries **0** statement sites, **0**
door calls and **0** `MATCH|MERGE` predicate matches — measured at this tree, `rg -n 'MERGE'
tortoise/derived_embedding.py` finds nothing: the header comment that used to quote
`MERGE (s:Source {url:$id})` was removed when main's callable-table resolution rewrote that header,
so the module contributes nothing to the `rg` side either. So `sites`, `files_with_sites`,
`unresolved`, `candidates`, `partial` and both door totals are unchanged and `--check` re-derives
`25 pinned counts match`. §1's reconciliation is re-measured at this tree: door **1,626 / 109**
(unchanged, exactly as the paragraph above predicted), and the verb predicate reads **2,333 / 144**
against the tool's **2,346 / 145** — the same one-file, 13-occurrence WHOLE-TEXT gap, which this
module neither widens nor narrows. ⛔ `#13447`'s review asked for this re-pin
because the required `differential` leg (`tools/cypher_inventory.py --check`) reads the two numbers
against each other and reds on `DRIFT files_scanned: doc=298 tool=299`. Appendix A is regenerated with
`--markdown` on this merged tree, so every paragraph above and the table it describes are one cut. ⛔
That is now **two** merges in a row on which the appendix rotted green — the `b8723c0f16` paragraph
above is the first — which is the argument for the byte-compare arm, not for re-cutting by hand.

**Where these SCALARS were last cut:** `origin/main` **`9d13dc1bf7`**, the last of this branch's
forward merges (`0774035055`, then `9d13dc1bf7`) — re-derived by RUNNING the tool on the FINAL
merged tree, never by arithmetic on the markers. `main`'s two commits between them move no census
scalar, so every number below is the `0774035055` cut's, re-measured here and unchanged. **This cut CORRECTS a pair it inherited stale rather than moving it.** The branch's previous
cut carried `ast_door_calls` **1573** / `non_cypher_door_calls` **260**, which were the `34bd33d22a`
tree's two scalars; `main`'s `#13249` (`bf3a7b8e77`) then converted the org purge's two
`public.graphs` reads from `query` to `query_all`, and `query_all` is **not** a `DOORS` entry
(`tools/cypher_inventory.py::DOORS`), so each conversion REMOVES one door call and adds no statement
site. The branch merged that commit (`56142ad8f1`) without re-recording the two scalars, so on this
merged tree they read **1571 / 258** while every other scalar holds: `sites` **1313** (`plain` **860**
— read **579**, write **281**), `candidates` **579**, `unresolved` **107**, `partial` **315**,
`files_scanned` **297**, `files_with_sites` **99**. §1's `rg` reconciliation is re-measured here (door
**1,625 / 108**, verb **2,343 / 144** whole-text, bare **1,631 / 109**), `--all-surface` reads
**9,055 / 820**, Appendix A is regenerated with `--markdown`, and `--check` reports **`25 pinned counts
match`**.

⛔ **Neither parent's scalar is the answer, and this cut is the measured proof:** this head's parent
read 1573 / 260 while `main`'s own cut at `bf3a7b8e77` recorded 1569 / 258, and the merged tree reads
**1571 / 258** — the branch's two Cypher sites (1313 = 1311 + 2) plus `main`'s two removed door calls.
A lane that carried either parent's figure forward, or reused the branch's pre-merge cut, would have
written a pin `--check` then accepted. Only running the tool says which tree you are holding.

**The cut before that:** `origin/main` **`34bd33d22a`**, forward-merged into the branchfor the third time (`54682177bc`, then `34bd33d22a`) — neither merge moved a count: they add no Cypher
statement site, so every scalar is unchanged from the `a218f8867b` cut and only Appendix A's
`file:line` rows move, which is why Appendix A is regenerated at each merge rather than trusted.

**Where the cut before that landed:** `origin/main` **`54682177bc`**, forward-merged into the branch
that re-cut them (PR #13290, `fix/embed-boundary`) on top of its own `a218f8867b` cut. That second
merge moved **no** count — it landed docs and a metering read that add no Cypher statement site and
no door call — so every scalar below is unchanged from the `a218f8867b` cut and only Appendix A's
`file:line` rows moved, which is why Appendix A is regenerated again here (`--check` → `25 pinned
counts match`). The `a218f8867b` cut, kept as the record of it:

**Where these numbers were cut:** `origin/main` **`a218f8867b`**, merged into the branch that
re-cut them (PR #13290, `fix/embed-boundary`) — re-derived by RUNNING the tool on that merged tree,
never by arithmetic on the markers. Two facts compose in this cut, and both were measured:

* **this PR** adds **two** Cypher statement sites, both `plain`/`read`, both in
  `tortoise/search_engine.py` (§7 names them) — and no non-Cypher door call;
* **`main`'s** move since the branch's previous cut adds **two non-Cypher** door calls (`#9559`'s
  `metering.get_postgres_residency`, the per-org residency reader's two control-plane reads) and
  **no** Cypher statement site.

So on the merged tree: `sites` 1311→**1313**, `plain` 859→**860** (read 578→**579**; the 281 write
half is unchanged), `candidates` 578→**579**, `unresolved` 106→**107**, `partial` 314→**315**,
`ast_door_calls` 1571→**1573**, and `non_cypher_door_calls` **260** (main's, carried through
unchanged). `files_scanned` stays 297 and `files_with_sites` 99: this PR's two new sites live in a
file that already carries sites, and so does the residency reader. §3's per-file table is re-ordered
(`tortoise/search_engine.py` 23→25), the `rg` reconciliation in §1 is re-measured on this merged tree
(1,626 / 2,342 with its predicates unchanged), Appendix A is regenerated with `--markdown`, and
`--check` reports **`25 pinned counts match`**.

> **The `rg` and `--all-surface` figures were re-run, not carried.** `rg -o
> '\.(ro_)?(query|execute)\s*\('` over the 297 product files reads **1,626 / 108**, `rg -io
> '\b(MATCH|MERGE)\s*\('` reads **2,329 / 141**, and `--all-surface` reads **8,954 / 812** on this
> tree. Every one of them moved from the previous cut, which is the reason the procedure above says
> "integrate before you measure" rather than "add your own diff to the number you inherited".

The paragraph below is `main`'s cut, kept as the record of it.

**Where THESE numbers were cut:** `#9559`'s branch, merged with `origin/main` **`9cb527275a`**, and
re-derived from that merged tree — not by arithmetic on the markers. The branch adds two non-Cypher
door calls (`metering.get_postgres_residency`, the per-org residency reader's two control-plane
reads) and **no** Cypher statement site, so `ast_door_calls` **1569→1571** and
`non_cypher_door_calls` **258→260** while `sites`/`plain`/`candidates` are unchanged (1311 / 859 /
578 — the 578 is the `plain` READ half, which is also the migration-candidate count). `files_scanned`
stays 297 and `files_with_sites` 99: the reader lives in a file that already carries sites. The
`rg` reconciliation in §1 is re-measured on this tree (1,626 / 2,330 / 1,632 bare / 2,064 / 2,402),
Appendix A is regenerated with `--markdown`, and `--check` reports **`25 pinned counts match`**.

The paragraph below is `main`'s cut that this merge brings in, kept as the record of it — the branch
merged it at `56142ad8f1` but never recorded its scalars, which is why the cut above CORRECTS them
rather than moving them.
**Where THESE numbers were cut:** `#13249`'s branch, merged with `origin/main` **`bf3a7b8e77`**, and
re-derived from that merged tree — not by arithmetic on the markers. The branch converts the two
`public.graphs` reads in the org purge from `query` to `query_all`, and `query_all` is **not** a
`DOORS` entry (`tools/cypher_inventory.py::DOORS`), so each conversion REMOVES one door call and adds no
statement site: `ast_door_calls` **1571→1569** and `non_cypher_door_calls` **260→258** while
`sites`/`plain`/`candidates` are unchanged (1311 / 859 / 578 — the 578 is the `plain` READ half, which
is also the migration-candidate count). `files_scanned` stays 297 and `files_with_sites` 99: both
conversions land in a file that already carries sites. The `rg` reconciliation in §1 is re-measured on
this tree (1,622 / 2,330 / 1,628 bare / 2,064 / 2,402 — measured at THAT tree: `bf3a7b8e77` reads
1,624 / 1,630 bare, and this branch's two conversions are what take it to 1,622 / 1,628. §1 carries the
figures at the head you are reading, which later commits have moved by one), Appendix A is regenerated with `--markdown`,
and `--check` reports **`25 pinned counts match`**.

⚠️ THREE of those `rg` figures moved by ONE at `#13265` (`34bd33d22a`), for the same reason as the row
below and from the same commit: `tortoise/record_writer.py:1723` is a COMMENT line containing
`MERGE (s:Source {url:$id})`, and this census counts LINES — so AT THAT HEAD the tool read 2,343 / 143
where it read 2,342 / 142, and `rg` read 2,330 / 142, 2,064 and 2,402 where it read 2,329 / 141, 2,063
and 2,401. ⛔ The other TWO did NOT move, and the reason is the predicate, not the commit: the DOOR
figure (`1,624` / `108` at `34bd33d22a`; `1,623` / `108` at `31bddb1dd9`) and the bare-door figure
(`1,630` → `1,629`) are drawn from a predicate `#13265` did not touch — it added **0** door calls and
exactly **1** verb occurrence (`git show 34bd33d22a -- tortoise/ | grep '^+' |
grep -cE '\.(ro_)?(query|execute)\s*\('` → `0`; `… | grep -oiE '\b(MATCH|MERGE)\s*\('` → `1`).
The 13-occurrence one-file whole-text gap and the ten-prose/three-Cypher split are UNCHANGED by it
(the added match is single-line, not cross-line, and §1 counts the same 13 sites — ten prose, three
Cypher examples). `record_projection.py` is the one file on both sides of that split: one of its two
matches wraps a Cypher example, where the next line opens the `MATCH` pattern, and the other wraps
prose, where the next line opens a parenthetical.
⛔ **AND IT MOVED AGAIN, TWICE, BEFORE THIS PR COULD MERGE — each figure bound to the ONE tree it was
measured on.** At `origin/main` **`31bddb1dd9`** the appendix `main` carried was stale in **96 of its
1,311 rows** over exactly two files: `#13330` (`3bcb6c6531`) added `+438 / −47` to
`tortoise/projection/__init__.py` (92 rows) and `#13353` (`8c03c0aab7`) added `+33` to
`tortoise/sdk.py` (4 rows) — and the row SETS were identical keyed by `(fn, shape, statement)`, so
that one was pure renumbering. At `origin/main` **`7b293004b9`**, the tree the cut BEFORE this one was
measured on, `main`'s appendix is stale in **1 of its 1,313 rows** — `tortoise/record_projection.py` moved from
`:7826` to `:7897` — and **`--check` reports `25 pinned counts match` on that tree too**. That is the
whole point: the pins are 25 SCALARS, the appendix is ~1,313 `file:line` rows, so neither staler head
could be caught by a pin. Reproduce either with `git show <base>:docs/architecture/CYPHER-INVENTORY.md`
versus a fresh `--markdown` **at that same base** — a cut taken at a later tree is a different pair
and reproduces a different number.

⚠️ That regeneration is not decorative at this head: `main`'s `#13115` (`9f327e1435`) moved code
inside files that already carried sites, so re-cutting the appendix moves ROWS while every SCALAR
stays put. Measured at the base it landed on **`6264dc670c`** against the appendix `origin/main` carried at
`34bd33d22a`: **787 rows added and 785 dropped** of 1,313 (`git show 34bd33d22a:docs/architecture/CYPHER-INVENTORY.md`
versus a fresh `--markdown`), because `main` inserted lines above hundreds of statement sites in
`tortoise/sdk.py` and `tortoise/hosted_api.py` — and **not one of the 25 pins moved**. That is the
exact `file:line`-versus-SCALAR gap this section describes, caught by regenerating the appendix
rather than by trusting the pins: `--check` passes on both trees while the appendix's `file:line`
column is stale on one of them.

⚠️ **THIS cut's own drift, measured against the appendix `origin/main` carried at `340d500491`:**
**237 rows added and 237 dropped** of 1,313 (`git show 340d500491:docs/architecture/CYPHER-INVENTORY.md`
versus a fresh `--markdown` at the MERGE tree **`48585c94ff`**, whose tree carries this branch's hunks). The 226
above are `main`'s; the extra **11** are
THIS BRANCH's own — the `#13348` hunks, which landed on `main` at `48585c94ff` — and they are a
different cause, not a rounding of the same one: these
comment/docstring hunks insert lines above EVERY ONE of that file's statement sites — at three
heights, so the shifts are not uniform (six rows move **+5**, one **+10**, four **+16**) — which is
what moves all 11 of that file's rows in one re-cut (a fresh cut at `340d500491`'s tree against a
fresh cut at `48585c94ff` differs in exactly those 11, and in no other file). 226 + 11 is the whole 237, and **not one of
the 25 pins moved** in either half. ⛔ `237/237` is bound to the MERGE tree because that is the only
tree that can produce it: measured on the base it landed on (`6264dc670c`, which carries none of this
branch's hunks) the same two commands give **`226/226`** — this branch's own 11 rows do not exist
there. (`787/785`, above, is NOT tree-sensitive: `34bd33d22a` against a fresh cut reads 787/785 at
`6264dc670c` **and** at `48585c94ff`.) Two figures, two different dependencies — and only one of them
can be got wrong by cutting at the wrong tree. ⛔ One note to keep straight, because it is where two
earlier revisions went wrong in opposite directions: the 11 are `#13348`'s own hunks that LANDED on
`main` at `48585c94ff` (`git diff --numstat 48585c94ff^ 48585c94ff -- tortoise/indexer/github_indexer.py`
→ `51 35`), so the `This PR's cut` paragraph above — which names `main`'s `48585c94ff` (#13348) as
touching that file while moving no census SCALAR — and this sentence agree: between `340d500491` and `6264dc670c`
that file takes no change at all (`git diff --name-only 340d500491 6264dc670c -- tortoise/` → empty),
and everything the 11 rows reflect arrives with `48585c94ff`. An earlier revision got the tree binding right and then defended
the attribution with "`main` inserted nothing into that file", which is true only of the
`340d500491 → 6264dc670c` interval and false of the commit the figure is measured at; the revision
before that mis-bound the figure. Same defect class this section names, twice.
⚠️ Earlier revisions of this sentence are RETIRED rather than reconciled, because each named a unit,
a metric or a base it did not measure: one said "31 of 1,313 rows" (`1,313` was that tree's LINE
count, not its row count — at `34bd33d22a` the table carried **1,311 rows over 1,313 lines**, while at
the base it landed on, `6264dc670c`, it carries **1,313 rows over 1,315 lines** — and `31` was
attributed to no metric), and another said "137 of 1,311 rows", measured against a `origin/main` that `#13317` has
since regenerated. ⛔ Every count in this paragraph is reproducible only from the tree named beside
it: the recipe that yields `237/237` at `48585c94ff` prints `226/226` at `6264dc670c`, so a reader who
re-cuts without checking which tree a figure was bound to will "correct" the figure that is right.
A count taken off the wrong unit, off a base that has since moved, or off an unnamed metric is the
defect class this paragraph exists to name.
**The cut before that, `main`'s own, kept as the record of it** — the PINS by `main`'s
**`05fe46e94e`**, re-derived at `origin/main` **`b8f56fdec4`**. ⚠️ Both columns below are the CENSUS's
own measurements at those two commits, not the marker values — the markers `main` carried into the
re-cut were themselves stale, which is why the two sets differ:

| what | measured at `534f3e1bee` (parent of the re-cut) | measured at `b8f56fdec4` |
|---|---|---|
| `sites` | 1309 (its marker said **1308**) | 1311 |
| `files` | 98 | 99 |
| `shape_plain` | 857 (its marker said **856**) | 859 |
| `ast_door_calls` | 1567 (its marker said **1565**) | 1569 |
| `files_scanned` | 297 | 297 (unchanged) |

`tools/cypher_inventory.py --check` was **RC=1** at `534f3e1bee` on six counts, so `05fe46e94e`
corrected six, not three: the three rows above (their stale markers in parentheses) **plus**
`candidates` (575→576), `shape_plain_read` (575→576) and `non_cypher_door_calls` (257→258).
(`files` 98→99 did NOT drift: the population stayed at 297 scanned files, and `tortoise/api.py`
gained its FIRST statement site inside `#12910`'s own diff — a file newly carrying sites, not a
count that was wrong.) Re-derived by running the tool at both commits and diffing the sets of
carrying files; nothing here is arithmetic on the marker values.

⛔ **Appendix A, however, was NOT re-cut by that commit, and this is the defect that keeps
recurring here:** the pins are 25 SCALARS, so an insertion inside a file that already carries
sites moves the `file:line` rows and moves no count. Measured at `b8f56fdec4`: `--check` prints
`25 pinned counts match` while **6 appendix rows name lines that no longer carry their statement** —
five in `tortoise/metering.py` (`measure_write_ops`, `_record_graph_storage_reading_locked`,
`get_graph_storage_reading`, `record_postgres_bytes_written`, and the reading writer below them)
and one in `tortoise/postgres_bytes.py`. This change regenerates Appendix A with `--markdown` at
that head (verified byte-identical to a fresh run) and adds
`tests/test_13098_cypher_inventory.py::test_the_doc_appendix_is_the_tools_own_output` so the next
main-move cannot repeat it — the appendix half of the procedure above, enforced instead of trusted
(⛔ `--markdown` was that procedure BEFORE #13098's split; the arm grades the RENDERED document now,
so a lane runs `--render` and pastes nothing back).

⛔ **And neither of those two carriers covers the numbers this file QUOTES, which is the third place
the same cut can leave stale.** The pins are 25 scalars and the appendix is `file:line` rows; §0's
`--all-surface` row (not a pin, deliberately), §1's `rg` cross-check and the prose that explains it
are neither. Measured at `a218f8867b`, with `--check` printing `25 pinned counts match`: that row
still said `8,908 / 805` against `8,939 / 810` on this tree, §1's bare case-sensitive count quoted the
NO-TYPE-FILTER population (`2,060` at that head, where the row is about `.py` files), and its stated
CAUSE for the 13-occurrence gap was wrong outright — see
§1. Re-derive the quoted prose too, not just the two carriers that are checked.

<details><summary>the previous cut (kept as history)</summary>

`origin/main` **`97fd713ffb`** — `sites` 1306→1308, `plain`
854→856 (read 573→575; the 281 write half is unchanged), `candidates` 573→575, `files_scanned`
296→297, `ast_door_calls` 1563→1565, the `rg` reconciliation in §1 re-measured on this tree, and
Appendix A regenerated with `--markdown`.

⛔ **The two sites this cut adds are READ-side, and one of them is not statically resolvable.** The
`#8430` review's F2 fix asks the engine once whether any stored row is readable at the query vector's
width before it lets a zero-row scan report `empty_results`; that probe's statement interpolates the
label and the seam expression, so it lands as a `plain`/`read` site marked **partial**. The #8429
review's empty-cohort probe (`_index_yields_any_node`) resolves to nothing and lands in
`unresolved` — which is why `unresolved` and `partial` moved with `sites` rather than one of them
standing still.

⛔ **The cut this one replaces is why the paragraph exists at all.** `#13133` re-cut
these pins to `1306` while it landed the four sites that make the tree measure `1308`: it INCREMENTED
the pin it inherited (`1302` + its own four) instead of re-deriving from the merged tree, so the two
`plain`/`read` sites `#13143` had already added to `tortoise/projection/entities.py` — `1302`→`1304`,
measured on `7c1df6e7d6` — stayed absorbed only on paper. Measured, not inferred: `--json` at
`7c1df6e7d6` reports 1304 sites with 0 in `tortoise/planned_occurrence.py`; at `97fd713ffb` it reports
1308 with that one file carrying exactly 4, and `tortoise/projection/entities.py` reads 54 at BOTH.
The numbers above are re-derived from the merged tree; this PR's own two sites and main's two
non-Cypher door calls are the whole difference from `97fd713ffb`'s re-derivation.

</details>

`.github/workflows/cypher-diff.yml` runs the **differential harness steps first and this census step
LAST**, deliberately: a base-drift pin must still red the job (the doc's numbers are then wrong), but
it must not be able to mask whether the harness can fail at all — which is exactly what it did before
the order was fixed (`#13098` review F8).

**The cut this branch (#13337, `fix/12943-cache-projection-residual`) makes — ONE non-Cypher door
call and TWO scanned files, and no Cypher statement at all.** Re-cut by RUNNING the tool on the tree
**merged with `origin/main` `f392bb67d5`**, never by arithmetic on the markers. `tortoise/cache_graph.py`
is new and carries no statement text: its `get_control_plane().query("graphs", select=…, filters=…)`
is the one non-Cypher door call, so `non_cypher_door_calls` 262→**263**, `files_scanned` 302→**304**,
and `ast_door_calls` 1580→**1581** (= 1318 + 263). `sites` **1318**, `unresolved` **103**,
`candidates` **586**, `files` **100**, `partial` **318** and every shape are unchanged — nothing in
this change is a query, so the migration metric §0 is about does not move.
⚠️ **The second scanned file is `main`'s, not this branch's.** `#14011` (PR #14065, main
`ac57b2d38a`) added `tortoise/usage_signal.py` and did not re-cut this doc, so `--check` was already
reporting `files_scanned: doc=302 tool=303` on `main` before this branch merged it. One re-cut carries
both, which is why a paragraph for one change explains two files.

**The cut this PR (#14012) makes — the SIX statement sites in TWO new product files — and it is the
first cut in this document whose new `plain` READS are migration candidates.** Re-cut by RUNNING the
tool on this tree, never by arithmetic on the markers.
`tortoise/resident_pin.py` (the bounded pin, `SEARCH-ARCHITECTURE.md` §7) and
`tortoise/outside_view.py` (what the fast layer does not hold) are product surface and each carries
sites, so `files` 100→**102** and `files_scanned` 304→**306**; `sites` 1318→**1324** and
`ast_door_calls` 1580→**1586** (= 1324 + 262, `non_cypher_door_calls` **262** unchanged — neither file
opens a non-Cypher door). The six sites split three ways: **two `plain` READS** — the resident key
list (`MATCH (n:{label}) RETURN n.{key_prop} AS key LIMIT {bound}`) and the resident count
(`MATCH (n:{label}) RETURN count(n)`) — which is why `plain` 868→**872** (read 586→**588**),
`candidates` 586→**588** and `partial` 318→**320** (both interpolate an identifier, the shape the
`???` marker exists for); **two `plain` WRITES** — the one `:Meta` declaration (`MERGE … SET n +=
$props`) and its removal (`MATCH (n:Meta {key:$key}) DETACH DELETE n`) — which keep `plain` write
282→**284** and stay `graph-maintenance`, because a pin declaration IS graph state and `#13083`'s
`record_only` shape is what will eventually move them; and **two `unresolved`** — the two
`_rows(graph, statement, params)` helpers, whose statement is a parameter, landing in the documented
over-report arm so `unresolved` 103→**105**. `adjacency` **293**, `ep` **32**, `ddl` **17**,
`traversal` **3** and `fulltext` **2** are unchanged, because none of the six is an edge pattern,
an epistemic scalar or a DDL statement. ⚠️ **The two new candidates are the migration metric moving
for a FEATURE, not for a cleanup**: this PR adds reads that are SQL-shaped by construction (they
count and list one tenant's cache keys), and the honest census counts them rather than exempting
them.

**The cut the capacity-notice merge (#14038, `feat/13998-threshold-emails`) makes — ONE new scanned
file that carries NO statement, and FOUR non-Cypher door calls.** Re-cut by RUNNING the tool on the
merged tree, never by arithmetic on the markers. `tortoise/capacity_notice.py` (#13998's copy,
thresholds, render and decision) opens **two** non-Cypher doors and `tortoise/supabase_control.py`
gains **two** more (its durable-mark read and its compare-and-swap write), so
`non_cypher_door_calls` 262→**266**, `files_scanned` 307→**309** (this lane's one new module plus
`#14263`'s `tortoise/relation_guards.py`, the cut recorded in §6 below) and `ast_door_calls`
1586→**1591** (= 1325 + 266). `sites` **1325** — `#14263`'s one `plain` read, this merge adding none
— `files` **102**, `unresolved` **105**, `candidates` **589**, `partial` **321** and every shape are
as the merged tree measures them; nothing THIS merge adds is a Cypher statement, so the migration
metric §0 is about does not move for it. §1's `rg` reconciliation is re-measured at this tree (door
**1,645 / 112** whole-text, verb **2,379 / 149**, bare **1,651 / 113**), and Appendix A is regenerated
with `--markdown` at this head — the two new files' six rows are in it, so a reader can resolve every
one.

**The cut this reconciliation (#14624, `cy-14610`) makes — ONE added non-Cypher door call, TWO pins move, and NO statement moves.** Re-cut by RUNNING the tool on the merged tree with the index RESOLVED (`origin/main` `ff10fb328891` folded in), never by arithmetic on the markers. This branch adds no scanned product module and no Cypher statement, so `sites` **1332**, `files` **103**, `files_scanned` **318**, `unresolved` **105**, `candidates` **594**, `partial` **324** and every shape and shape-role pin hold. `tortoise/record_allocator.py::provision_graph_record`'s derived-floor read (`cur.execute(JOURNAL_COUNT_SQL, (org_id, graph_id))`, #14582's arm) opens ONE non-Cypher door, so `non_cypher_door_calls` 267→**268** and `ast_door_calls` 1599→**1600** (= 1332 + 268) — the `+1` is ATTRIBUTED rather than assumed: `git diff origin/main...HEAD -- 'tortoise/' | grep '^+' | grep -cE '\.(query|ro_query|execute)\('` reads **1**, and the one hit is that call. `--check` printed DRIFT for exactly those two pins before this re-cut. ⛔ **The re-cut moved the ANCHORS and this paragraph but NOT the three other PUBLICATIONS of the same pair, which is the false PASS `differential` caught (#14624): §0's `non-Cypher door calls` table row and `AST door calls` row, §1's decomposition line, and §1's door-predicate deck all still read `267` / `1,599` while the anchors read `268` / `1,600` — `tools/cypher_inventory.py --check` was GREEN over that tree, because it grades the anchor comments and nothing else.** All four are re-cut here to the measured pair (`--json` → `rg_totals`: `lines_door_calls` **1,655** across `files_door_calls` **113**, `door_occurrences_without_a_call` **55**, `door_occurrences_on_call_lines` **1,600**; a bare `rg -o` over `tortoise/` reads **1,661 / 114**, still the same 6-occurrence one-test-module gap), so the reconciliation now closes as `1,655 − 55 = 1,600 = 1332 + 268`. ⚠️ Over the UNRESOLVED index the same tool read `files_scanned` **320** — the conflicted-path double-count this section records — so every figure above was taken only after `git add` resolved the tree, and `git ls-tree -r --name-only HEAD tortoise | grep '\.py$' | grep -v '^tortoise/test_' | wc -l` and `git ls-files` both read **318** against the tool's own 318.

**The cut this conflict resolution makes — ONE added non-Cypher door call, TWO pins move, and NO
statement moves.** `tortoise/record_writer.py::_bound_provision_statements` scopes the creation hook's
statement half over the transaction (`cursor.execute("SELECT set_config('statement_timeout', %s, true)",
…)`), which the census folds to `non_cypher_door_calls` — a SQL call, not a Cypher statement — so
`non_cypher_door_calls` 268→**269** and `ast_door_calls` 1600→**1601** (= 1332 + 269). `sites` **1332**,
`files` **103**, `files_scanned` **318**, `unresolved` **105**, `candidates` **594**, `partial` **324** and
every shape and shape-role pin hold: no statement was added, removed, re-classified or re-shaped, so
§0's migration metric does not move. ⛔ ALL FOUR publications of the pair are re-cut together, which is
the `#14624` paragraph's lesson rather than a preference: §0's two table rows, §1's decomposition
(`1,656 occurrences` / `− 55` / `= 1,601` / `1332 + 269`), §1's door-predicate deck, and the anchors
below. §1's rubric moves by exactly the one occurrence: `lines_door_calls` **1,656** across
`files_door_calls` **113** with `door_occurrences_without_a_call` **55**, so the reconciliation closes as
`1,656 − 55 = 1,601 = 1332 + 269`; a bare `rg -o` over `tortoise/` reads **1,662 / 114**, the same
6-occurrence one-test-module gap. Measured with the tool's own `--json` on the merged tree with the
index RESOLVED (`--check` now prints `25 pinned counts match`), never by arithmetic on the markers.

**The cut this PR (#15147 S2+S3, `fix/15147-event-lifecycle`) makes — TWO `plain` statement sites in
ONE new product module, and ONE site the same change REMOVED from `tortoise/sdk.py`.** Re-cut by
RUNNING `tools/cypher_inventory.py` on this tree and on `origin/main` in a detached worktree, never by
arithmetic on the markers: `--check` reads `25 pinned counts match` at that base, so the eight pins
below are this head's own readings rather than a carried pair. `tortoise/decision_lifecycle.py` is new
and carries both of the decision's reads — `_decision_rows` (the recent-decisions read; `partial`,
because its label and predicate arrive by interpolation) and `stored_event_lifecycle` (the stored
triple the decision state table merges a write over) — so `sites` 1336→**1337**, `files` 104→**105**,
`files_scanned` 328→**329**, `candidates` 598→**599**, `partial` 330→**331**, `plain` 885→**886**
(read 598→**599**, write **287** unchanged) and `ast_door_calls` 1611→**1612** (= 1337 + the unchanged
`non_cypher_door_calls` **275**). ⛔ **The `+2` / `−1` split is ATTRIBUTED, not assumed:** `--json`'s
`rows` carry both new sites under `tortoise/decision_lifecycle.py` (`:81`, `:140`), and the site this
change REMOVED is the inline `MATCH (e:Event) WHERE e.eventId = $id OR e.id = $id …` that
`sdk._update_entity` used to spell for itself — it calls `stored_event_lifecycle` now, so
`tortoise/sdk.py` loses the row it would otherwise have kept. That asymmetry is why the site total
moves by ONE while two rows are new, why `partial` moves by ONE (the removed `sdk.py` row was not
partial) and why `candidates` moves by ONE (both new rows are `candidate:SQL-shaped`, and so was the
one removed). `unresolved` **103**, `adjacency` **294** (193/101), `ep` **32** (21/11), `ddl` **17**,
`traversal` **3** and `fulltext` **2** are UNCHANGED — neither new row is an edge pattern, an
epistemic scalar or a DDL statement — and `plain` write stays **287** because neither read mutates the
graph.

**The cut this PR (#14858, `e2e-teardown`) makes — TWO new statement sites in an existing module, both `plain` WRITEs, and no other product pin moves.** Re-cut by RUNNING the tool on this head with the index RESOLVED (`origin/main` `9c18a0a475b7a` folded in), never by arithmetic on the markers. `tortoise/hosted_api.py::register_user`'s registry lane now seeds the sub-org's owner membership on the same `reg-<sha256(email.lower())[:12]>` anchor the Supabase lane already used — `CREATE (m:Membership {…})` — and its rollback retires it (`MATCH (m:Membership {org_id: $id}) DETACH DELETE m`), so `sites` 1332→**1334**, `shape_plain` 880→**882** (read **594** unchanged, write 286→**288**), `shape_plain_write` 286→**288** and `ast_door_calls` 1601→**1603** (= 1334 + the unchanged **269** non-Cypher calls). `files` **103**, `files_scanned` **319**, `unresolved` **105**, `candidates` **594**, `partial` **324**, `non_cypher_door_calls` **269**, `adjacency` **293**, `ep` **32**, `ddl` **17**, `traversal` **3** and `fulltext` **2** are ALL unchanged — neither site is a read, so the migration metric §0 is about does not move. ⛔ **The `+2` is ATTRIBUTED, not assumed**: `git diff origin/main...HEAD -- 'tortoise/' | grep '^+' | grep -cE '\.(query|ro_query|execute)\('` reads **2**, and both are in that one function. ALL FOUR publications of the pair are re-cut together (the `#14624` lesson): §0's table rows, §1's decomposition (`1,658 occurrences` / `− 55` / `= 1,603` / `1334 + 269`), §1's door-predicate deck, and the anchors. §1's door halves move by exactly those two occurrences — `lines_door_calls` **1,658** across **113** files (the file count does not move: `hosted_api.py` already carried sites), bare `rg -o` over `tortoise/` **1,664 / 114**, the same 6-occurrence one-test-module gap. ⛔ **The VERB halves are NOT this PR's, and the attribution is the honest part:** this cut's `+1` matched line is the rollback's own `MATCH (` — `git diff origin/main...HEAD -- 'tortoise/' | grep '^+' | grep -ciE '\b(MATCH|MERGE)\s*\('` reads **1** — while the deck moves `2,416 → 2,418` and `152 → 154` files against the figures the previous cut carried, so the OTHER `+1` and the extra carrying file landed on `main` between that cut's base and this rebase target. Those faces are UNPINNED (the verb total is not one of the 25), which is why `--check` was green over the drift, and both gap identities §1 states are UNCHANGED by this PR (13-occurrence whole-text gap: 2,418 − 2,405; 87-occurrence no-type-filter gap: 2,495 − 2,408, whose enumerated `*.ts`/`*.mjs`/`*.sh` breakdown still sums to 87). `--check` printed DRIFT for exactly `sites`, `shape_plain`, `shape_plain_write` and `ast_door_calls` before this re-cut, and prints `25 pinned counts match` after it.

**The cut this conflict resolution (`feat/14910-integration-12` × `origin/main` `092361dc4c2a`) makes — TWO cuts compose, and every pin is their UNION, re-derived rather than concatenated.** The branch's own cut (recorded above) adds TWO `adjacency` sites and ONE scanned product module; `main`'s `#14858` cut (recorded above) adds TWO `plain` WRITEs in `tortoise/hosted_api.py`. Neither side could state the merged figure, and the conflict was exactly where the union lives: `main` read `adjacency` **293 / 192 / 101** with `shape_plain_write` **288**, this branch read `adjacency` **295 / 193 / 102** with `shape_plain_write` **286**. Re-cut by RUNNING the tool on the merged tree with the index RESOLVED, never by arithmetic on the markers: `sites` **1336** (1332 + 2 + 2), `shape_plain` **882** (write **288**), `adjacency` **295** (read **193**, write **102**), `files_scanned` **320**, `ast_door_calls` **1605** (= 1336 + the unchanged **269** non-Cypher calls); `files` **103**, `unresolved` **105**, `candidates` **594**, `partial` **324** and every other shape and shape-role pin hold. `--check` printed DRIFT for exactly `sites`, `files_scanned`, `shape_adjacency`, `shape_adjacency_read`, `shape_adjacency_write` and `ast_door_calls` against `main`'s version of this document before this re-cut, and prints `25 pinned counts match` after it. §1's deck is re-measured at the same tree — door `lines_door_calls` **1,660** across **113** files (bare `rg -o` over `tortoise/` **1,666 / 114**), verb **2,409 / 153** against the tool's whole-text **2,423 / 154** with its one-file gap now **14** occurrences — so the residual still closes as `1,660 − 55 = 1,605 = 1336 + 269`.

**The cut this fix lane (`feat/14910-integration-12`, the PR #14912 fixer head) makes — ONE statement site RETIRED, not moved: the stage-2 attach stops being a hand-rolled door call.** `tools/sdk_privatise.py --check` is a WHOLE-TREE RATCHET over untyped `.update` / `.query` / `.delete` receivers, and it red the required `surface-guard` leg at the previous head with `+14 proj.g.query` and `+10 record.update` against the merge base — every one of them this branch's own. Converting them is the ratchet's stated remedy ("type the receiver, or convert the call"), and it changes this census: (a) the stage-2 SOURCE READ became `proj.g.ro_query(…)` — still a door call (`\.(?:ro_)?(?:query|execute)\s*\(` matches the RO verb), so it moves NO census count; (b) the stage-2 ATTACH became `proj._link_source(nid, "session:<id>")` — the ONE source-link writer, idempotent and stub-minting — which is no longer a door call at all, so its statement RETIRES. Re-cut by RUNNING the tool on this tree, never by arithmetic on the markers: `sites` 1336→**1335**, `adjacency` 295→**294** (read **193** unchanged, write 102→**101**), `ast_door_calls` 1605→**1604** (= 1335 + the unchanged **269** non-Cypher door calls), while `shape_plain` **882** (594/288), `shape_ep` **32**, `shape_ddl` **17**, `shape_traversal` **3**, `shape_fulltext` **2**, `unresolved` **105**, `files` **103**, `files_scanned` **322** (this lane does not move it: the two scanned product modules this head added — `tortoise/admission.py` and `tortoise/connection_dispatch.py` — were already inside the reading before this cut), `candidates` **594** and `partial` **324** all hold. `--check` printed DRIFT for exactly `sites`, `shape_adjacency`, `shape_adjacency_write` and `ast_door_calls` before this re-cut, and prints `25 pinned counts match` after it. ⛔ **The two halves are ATTRIBUTED by command, not assumed:** `git diff -- 'tortoise/' | grep -cE '^-.*\.(query|ro_query|execute)\('` reads **2** removed and the `^+` form **1** added (the read's `query`→`ro_query`), so the door deck moves by exactly ONE — `lines_door_calls` 1,660→**1,659** across **113** files (bare `rg -o` over `tortoise/` 1,666→**1,665 / 114**, the same **6**-occurrence one-test-module gap); the removed attach statement carried BOTH a `MATCH (` and a `MERGE (` (**2** removed, **0** added on the `\b(MATCH|MERGE)\s*\(` form), so the verb deck moves 2,423→**2,421** whole-text / **154** files and 2,409→**2,407** line-based / **153**. Both gap identities §1 states are UNCHANGED (whole-text **14** = 2,421 − 2,407; no-type-filter **87** = 2,497 − 2,410), which is the check that these faces were re-measured rather than re-worded. The residual still closes as `1,659 − 55 = 1,604 = 1335 + 269`.

**The cut this lane (#13450, `fix/13450-census`) makes — THREE sites become `partial` and NOTHING else moves: no statement is added, removed or re-shaped, so §0's migration metric does not move.** Re-cut by RUNNING the tool on this tree, never by arithmetic on the markers. All three sites already existed; what changed is that each now takes its currency predicate from the ONE declaration — `f"WHERE {_terminal_excluded('n.status')} …"` — instead of spelling the terminal vocabulary inline (`_mark_dirty`'s `ep_dirty` persist WHERE, `_hydrate_dirty_roots`' read of the same flag — the pair must answer one question — and `_review_prune`'s incoming-NAND "challenged" leg), so the `{}` folding marker enters their digest and `partial` 324→**327**. `sites` **1334**, `shape_plain` **882** (594/288), `adjacency` **294** (193/101), `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2**, `unresolved` **105**, `candidates` **594**, `files` **103**, `files_scanned` **322**, `non_cypher_door_calls` **269** and `ast_door_calls` **1603** are ALL unchanged — and every §1 face holds, because neither statement moved between read/write, neither file is new, and no door call was added. `--check` printed DRIFT for exactly `partial` (`doc=324 tool=326`, then `326`→`327` as the third site converted) before this re-cut, and prints `25 pinned counts match` after it. ⛔ BOTH publications of that figure are re-cut together (§0's prose and the anchor below), which is the `#14624` lesson rather than a preference: `--check` grades the anchors and nothing else.

**The cut this lane (#14978, `fix/14924-nand-seam`) makes — THREE scanned product modules and NOTHING else: no Cypher statement is added, removed or re-shaped, so §0's migration metric does not move.** Re-cut by RUNNING the tool on the tree merged with `origin/main` `4dc313b5afd12`, never by arithmetic on the markers. `tortoise/constraint_incompatibility.py` (the arithmetic legs over typed quantities), `tortoise/declared_constraints.py` (the pack-declared rule reader) and `tortoise/declared_relations.py` (the declared-relation reader) are product surface and the census SCANS them, so `files_scanned` 324→**327** — the same class of move `#14011`'s `usage_signal.py` and `#14923`'s `confidence_comparison.py` made. Every other pin holds: `files` **103** (none of the three carries a site), `sites` **1334**, `shape_plain` **881** (594 read, 287 write), `adjacency` **294** (193/101), `ep` **32**, `ddl` **17**, `traversal` **3**, `fulltext` **2**, `unresolved` **105**, `candidates` **594**, `partial` **327**, `non_cypher_door_calls` **276** and `ast_door_calls` **1610** (= 1334 + 276). `--check` prints `25 pinned counts match` at this head, and the ONLY pin that this rebase moved was `files_scanned` (`doc=324 tool=327`). ⛔ **The `+3` is ATTRIBUTED, not assumed**: `git diff --name-status --diff-filter=A origin/main -- 'tortoise/'` names exactly those three paths as `A`, and the door predicate reads **0** in all three — `grep -cE '\.(ro_)?(query|execute)\s*\('` **0 / 0 / 0** — so the door deck does not move at all: `lines_door_calls` **1,665** across **114** files (bare `rg -o` over `tortoise/` **1,671 / 115**, the same **6**-occurrence one-test-module gap), `− 55` occurrences on a line carrying no door call, and the reconciliation closes as `1,665 − 55 = 1,610 = 1334 + 276`, every figure the tool's own `--json` at this head. ⛔ **The VERB face moves anyway, and the move is NOT Cypher — say it plainly rather than let a reader count it as a statement**: the tool's whole-text verb total reads **2,423 / 154 → 2,435 / 155** (`origin/main` `a42840581278f` measured at its own tree against this one, both by `--all-surface`-free `--json`), and the `+12`/`+1` is this branch's own Python `re` method calls in `tortoise/constraint_incompatibility.py` — eleven `re` matches (`_THOUSANDS`, `_DECIMAL_COMMA`, `_RANGE_AFTER`, `_CAP_CONTINUATION`, `_BOUND_TRAILING`, `_FINE_PERIOD` twice, `_YEAR_TOKEN` twice, and two bare `re.match(` calls) plus the uppercase `MATCH (` in the trailing-table docstring, which is the only case-SENSITIVE hit of the twelve — matched by the case-insensitive `\b(?:MATCH|MERGE)\s*\(` predicate (it matches `.match(`, which is the documented upper-bound arm and not a door call). `git diff origin/main...HEAD -- 'tortoise/' | grep '^+' | grep -ciE '\b(MATCH|MERGE)\s*\('` reads **12**, and all twelve are those lines; the door form over the same diff reads **0**. These faces are UNPINNED — which is why `--check` is green over them — so they are RE-MEASURED at this merged tree rather than carried: the `rg -io` population pair **2,409 / 153 → 2,421 / 154** against the tool's **2,435 / 155** (the 14-occurrence, one-file WHOLE-TEXT gap unchanged), `-t py` without the test-module exclusion **2,133** case-sensitive / **2,424** case-insensitive, and `-i` with no type filter **2,511** — so both gap identities §1 states hold (whole-text **14** = 2,435 − 2,421; no-type-filter **87** = 2,511 − 2,424), and the verb-at-end-of-line scan reads **192** = **14** cross-line + **178** plain, the cross-line classification unchanged. The residual still closes as `1,665 − 55 = 1,610 = 1334 + 276`, and no Appendix A row is added or re-derived: none of the three new modules carries a statement, and this branch touches no module whose body carries one. §1's `--all-surface` row is re-measured at both trees rather than carried: **9,259 / 869 / 2,658** at `origin/main` `4dc313b5afd12` against **9,259 / 869 / 2,670** here — `sites` and `files_with_sites` IDENTICAL, the `+12` scanned `.py` files being this branch's own added paths (three product modules, `tests/test_14924_nand_constraint.py`, and the eight `evals/` harness modules), none of which carries a census-visible site. ⚠️ **`main`'s OWN §1 read `2,420 / 154` at a head whose tree measures `2,423 / 154`** — the doc's verb face was already three occurrences stale on `main`, which no pin could catch (the verb total is not one of the 25), so both operands above are `rg`'s and the tool's own output at the two trees and never a figure copied out of the base's prose. ⚠️ **An earlier cut of THIS paragraph typed `2,423 / 154 -> 2,427 / 155`, `2,409 / 153 -> 2,413 / 154`, `2,132 / 2,416`, `2,503` and a `+4` attribution to two `_FINE_PERIOD` calls** — true at its own head, false here: the delta is TWELVE occurrences and the module's call set grew with the thousands/decimal-comma and affirmation work that landed later on this branch. The gap identities are what stayed constant while the operands moved, which is why they are stated as identities rather than as absolutes.

<!-- cypher-inventory:sites = 1337 -->
<!-- cypher-inventory:files = 105 -->
<!-- cypher-inventory:files_scanned = 329 -->
<!-- cypher-inventory:unresolved = 103 -->
<!-- cypher-inventory:candidates = 599 -->
<!-- cypher-inventory:shape_adjacency = 294 -->
<!-- cypher-inventory:shape_ddl = 17 -->
<!-- cypher-inventory:shape_ep = 32 -->
<!-- cypher-inventory:shape_fulltext = 2 -->
<!-- cypher-inventory:shape_plain = 886 -->
<!-- cypher-inventory:shape_traversal = 3 -->
<!-- cypher-inventory:shape_unresolved = 103 -->
<!-- cypher-inventory:shape_plain_read = 599 -->
<!-- cypher-inventory:shape_plain_write = 287 -->
<!-- cypher-inventory:shape_adjacency_read = 193 -->
<!-- cypher-inventory:shape_adjacency_write = 101 -->
<!-- cypher-inventory:shape_ep_read = 21 -->
<!-- cypher-inventory:shape_ep_write = 11 -->
<!-- cypher-inventory:shape_ddl_ddl = 17 -->
<!-- cypher-inventory:shape_traversal_read = 3 -->
<!-- cypher-inventory:shape_fulltext_read = 2 -->
<!-- cypher-inventory:shape_unresolved_unresolved = 103 -->
<!-- cypher-inventory:non_cypher_door_calls = 275 -->
<!-- cypher-inventory:ast_door_calls = 1612 -->
<!-- cypher-inventory:partial = 331 -->

**The cut this PR (#15087, `fix/13989-projection-eviction`) makes — ONE new scanned product module carrying ONE `plain` READ, plus ONE edit that carries none — re-cut by RUNNING `tools/cypher_inventory.py` on this tree, never by arithmetic on the markers.** `tortoise/projection_eviction.py` is `#13989`'s working-set policy: it resolves a ledger key to the graph's internal node id before the executor probes it, with `MATCH (n:<label>) WHERE n."id" = $key RETURN id(n) LIMIT 1` — one node, one key, no traversal, no adjacency, no fulltext, no EP, so §2's precedence makes it `plain` and §3 calls it **`plain` READ — a migration candidate** (the same shape §5's item 1 lists as already served by `record_serve`). So `sites` 1334→**1335**, `shape_plain` 881→**882** (read 594→**595**, write **287** unchanged), `shape_plain_read` 594→**595**, `candidates` 594→**595**, `files` 103→**104**, `files_scanned` 327→**328**, `ast_door_calls` **1610** (= 1335 + the **275** non-Cypher door calls at this tree) and `partial` 327→**328** (`projection_eviction._resolver` builds its label through `_quote_identifier`, so the statement is not a literal), while `unresolved` **105**, `non_cypher_door_calls` **275**, `adjacency` **294**, `ep` **32**, `ddl` **17**, `traversal` **3** and `fulltext` **2** held **AT THAT CUT'S BASE**. ⛔ **Those are not the shipping figures, and this sentence used to read them as if they were**: the paragraph below records the `#15117` re-cut on the tree this branch actually ships, which moves `unresolved` 105→**103**, `candidates`/`shape_plain_read` 595→**597** and `shape_plain` 882→**884** — so the LIVE values AT THAT CUT were **884** (read **597** + write **287**), `candidates` **597**, `unresolved` **103**. ⛔ THOSE WERE NOT THE ANCHORS AT THE HEAD EITHER, and the tell is the same one this file keeps re-learning: `main`'s `#15158` added ONE classified site after that cut, so the anchors at the head you are reading publish `sites` **1336**, `plain` **885** (read **598**), `candidates` **598**, `unresolved` **103**, `ast_door_calls` **1611** — read `--check`'s own output rather than this sentence, which stopped describing the anchors the moment `main` moved. The `#15117` paragraph below is that cut's reading; this one is its own base. The second edit — `tortoise/allowance_gate.py`, the `make_room` seam and the note that names the sum-across-graphs cause — carries NO statement and moves no pin (`git diff` on it adds no `MATCH`/`MERGE` and no door call). Re-derived by RUNNING the tool at this head (`--check`: **25 pinned counts match**), never by arithmetic on the markers. ⚠️ **The pair this paragraph used to carry — `non_cypher_door_calls` **276** beside `ast_door_calls` **1611** — was a STALE PARENT's reading presented as this tree's, and the tell is its own arithmetic: `1335 + 276 = 1611` is a sum of one run's site count and an older run's door count.** The tool reads **275** and **1610** here, so `ast_door_calls` = **1335** classified + **275** non-Cypher — the total did not move only because the two operands moved in OPPOSITE directions on `main` (one non-Cypher door call left, one Cypher site arrived), which is exactly the shape a `before→after` delta written in this file cannot see. Corrected against the run, not against the previous sentence.

**The cut this base already carried and did NOT re-cut — `#15117` (`c50f38d3cf`, "explore_connections — one walk, two views") flipped TWO sites from `unresolved` to `plain` READS and left every publication stale; this lane re-cut them because its own `differential` leg runs `--check` over the tree.** Re-derived by RUNNING `tools/cypher_inventory.py` on this tree, never by arithmetic on the markers: `unresolved` 105→**103**, `shape_unresolved` 105→**103**, `shape_unresolved_unresolved` 105→**103**, `candidates` 595→**597**, `shape_plain_read` 595→**597**, `shape_plain` 882→**884** (write **287** unchanged) and `partial` 328→**330**, while `sites` **1335**, `files` **104**, `files_scanned` **328**, `non_cypher_door_calls` **275**, `ast_door_calls` **1610** and every OTHER shape and shape-role pin hold. ⛔ **The move is a RE-CLASSIFICATION, not new statements — which is why `sites` does not move and why the delta cannot be read off the site count:** the two statements existed before that PR and were counted in `unresolved` (the documented over-report arm); after it they resolve statically, so they enter `candidates` and `partial` (both statements interpolate their label) without adding a site. `git diff` of that commit over `tortoise/` adds **2** `MATCH (` occurrences and the site total is unchanged, which is the signature of the same two statements being folded now rather than counted as parameters. ⚠️ FOUR publications moved with it, and `--check` alone would not have caught three of them (the `#14624` class): §0's `plain` row (`595 read` → `597 read`), §0's `plain` READS table row (`595` → `597`), §0's `unresolved` row (`105` → `103`), §0's narrative (`595 of 1335 (44.6 %)` → `597 of 1335 (44.7 %)`) and its closing sentence. Re-cut by RUNNING the tool at this head (`--check`: **25 pinned counts match**) and verified by the doc-vs-tree arms (`TORTOISE_CYPHER_DOC_PIN=1`: **156 passed**), never by arithmetic on the markers.

⛔ **AND THE ANCHORS WERE NOT ENOUGH — the §1 PUBLICATIONS were re-cut here, because `--check` grades the anchor comments and nothing else (the `#14624` class, reproduced on this very PR).** The first cut of this branch moved the 25 anchors and §0's table, so `--check` printed `25 pinned counts match` while §1 still published the OLD pair; the doc-vs-tree arms (`TORTOISE_CYPHER_DOC_PIN=1`) then red **nine** tests over it — `test_the_published_decomposition_names_the_measured_operands`, `test_the_narrative_pin_refuses_an_in_section_decoy` and all seven rows of `test_every_anchored_arm_refuses_a_duplicate` — which is exactly the false PASS §7 warns a re-cutter about. Re-cut here, **as THAT cut published them**: §1's decomposition, §1's product-surface row, §0's finding line, §3's `plain` role split and §1's door deck (`1,665` occurrences across `115` files, `−55`, and the call-line/AST pair the deck closes on). ⛔ **Those five readings belong to the earlier cut, and every one of them has been re-cut AGAIN since — the fold paragraph below is the ONLY place this head's operands are stated**, where both sides of the deck's arithmetic are that tree's. Quoting the earlier cut's `sites` beside this head's deck is the mixed-tree defect this document keeps re-learning, and it is why the figures are published once, at the fold, instead of twice here. ⛔ **The VERB figures beside them are re-measured rather than carried, and the move is NOT this PR's:** the tool reads `2,470` across `156` files against `rg -io`'s `2,456 / 155`, the **14-occurrence, one-file** whole-text gap UNCHANGED (so both gap identities still hold), while the prior cut carried `2,435 / 155`; this PR contributes **NO** verb occurrence inside the population at this head (`git diff origin/main...HEAD -- 'tortoise/' | grep '^+' | grep -ciE '\b(MATCH|MERGE)\s*\('` reads **0**; `tortoise/projection_eviction.py` carries **2** verb occurrences and **1** door call, the same as `origin/main`'s copy — the `1`/`1` this sentence used to attribute to this PR is now `main`'s own), so the whole `+35` is `main`'s movement between that cut's base and this head and is STATED as a delta of two readings rather than attributed file-by-file. The case-sensitive / no-type-filter parenthetical and the verb-at-end-of-line scan were re-measured at this tree too (`2,145` / `2,456` over the `.py` population, `2,147` / `2,459` with the test-module exclusion dropped, `2,148` / `2,552` with no type filter, end-of-line `192` = `14` cross-line + `178` comment-only), and the non-`.py` enumeration re-counted to sum to the `93`-occurrence gap it explains.

**The cut this conflict resolution (`fix/15097-explore-one-walk` x `origin/main` `76f477571c`) makes — FIVE pins, and NONE of them is this branch's: it re-cuts the drift `main`'s `#15158` (`8b19a388`, `_summarize_structure`'s ONE label-scoped read split into two disjoint legs) left uncut, tracked as `#15185`.** Re-derived by RUNNING `tools/cypher_inventory.py` at the MERGED tree, never by arithmetic on the markers, and specifically NOT by resolving the conflicted doc to `main`'s numbers — main's numbers are the RED side here. `sites` 1335 -> **1336**, `candidates` 597 -> **598**, `shape_plain` 884 -> **885** (`shape_plain_read` 597 -> **598**; `shape_plain_write` **287** unchanged), and `ast_door_calls` 1610 -> **1611** (= the new 1336 + the unchanged **275**). EVERY other pin is UNCHANGED, which is what makes this a pin re-cut and not a re-walk: `files` **104**, `files_scanned` **328**, `unresolved` **103**, `shape_unresolved` **103**, `shape_unresolved_unresolved` **103**, `partial` **330**, `non_cypher_door_calls` **275**, `adjacency` **294** (193/101), `ep` **32** (21/11), `ddl` **17**, `traversal` **3**, `fulltext` **2**. The same figures are re-cut in the PROSE the pins do not grade — §0's table and its `44.7 %` -> **44.8 %** (598 / 1336 = 44.76 %), §1's deck (`1,666` door occurrences, `2,470` verb occurrences, `1,611` on a call line) and its six-figure `rg` parenthetical, §3's shape table and its sum, and §4's two `597` references -> **598** — because a green `--check` over stale prose is the `#14624` false-PASS class this document exists to refuse. The branch contributes NOTHING to the census and that is measured: `--json` at `origin/main` `76f477571c` in an extracted, `git add -A -f`-indexed tree reads the SAME `sites` **1336** / `files_scanned` **328** / `partial` **330** / `non_cypher_door_calls` **275**, and this PR adds no `.py` file (`git diff --name-status --diff-filter=A origin/main..HEAD -- '*.py'` names nothing).

---

<!-- ⛔ THE ROWS BELOW ARE GENERATED, NEVER AUTHORED. -->
<!-- `tools/cypher_inventory.py --render` writes this document: the tracked source
     `docs/architecture/CYPHER-INVENTORY.src.md` (prose + the 25 pins, which is what
     `--check` reads) plus Appendix A's table, appended from the live tree. Never
     hand-edit the rows, and never paste them back into the source — both `--render`
     and `--check` REFUSE a source that carries a census row. -->

## Appendix A — every statement site, by shape

> **Generated, not committed — and this source carries none of it.** The rows are
> appended from the live tree by `uv run python tools/cypher_inventory.py --render`,
> which is why this tracked file stops here: it holds the prose and the 25 pins,
> never a census row. Both `--render` and `--check` REFUSE a source that carries
> one, so the table is the generator's output at the tree you render.
