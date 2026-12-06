"""Content pins for the `file:line` cites the living architecture/research docs carry.

THE DEFECT THIS PINS
--------------------
A document tells its reader to open a line, and the line it names is not the line it
quotes. A stale number reads exactly like a correct one, so the passage is silently
discounted — and a `⚠️ CORRECTED` marker records that the text CHANGED, never that the
change was RIGHT. Each row here is therefore
`(document, cite token, target file, 1-based line, verbatim fragment)` and grades the
TARGET line's CONTENT, not a delta someone applied to a number:

* the document no longer carries the cite token (the row was re-pointed or dropped), or
* the named line does not contain the fragment the document quotes for it.

Both are reachable states, and both are why this file grades content: the shipped defect
the instrument was written for was a FALSE CORRECTION — a re-derivation pass that applied
its own `+3` twice to a cite that already carried it, and re-pointed a correct address
onto the unrelated note below it.

WHAT THIS FILE NO LONGER CARRIES (2026-11-23, the test-bureaucracy cut)
----------------------------------------------------------------------
The retired centre of this file was `docs/architecture/CAPABILITY-PLACEMENT-AUDIT.md`:
101 of the 119 rows it held at the rebased base (`origin/main` `0fbfbb5b210c`) pinned
that one document — 88 naming the `_AUDIT` constant, thirteen spelling the path
literally — and ~3,100 lines of apparatus around them graded its prose (its header's own
enumeration, its re-measured figures, its section-by-section cite families, its
`main`-set census). That document is a CENSUS — the audit's own verdict
(`#11081`, comment 7107649723, row B2) is *"none — it is a census of where capabilities
sit"*, i.e. a documentation defect and never a product break. Its cost is the pin loop itself:
B2's own count is **208** line-pinned cites, so every lane that inserted above one had to
re-derive the table
(the audit's own figure for that loop is ~45 runner-hours/day), and at the head that read was
taken two PRs still carried hunks into this document and this file (`#14296`, `#14140`, read with
`gh pr list --json files`; both have since CLOSED unmerged, so that set is now empty). `#14038` is the third, and it is MERGED — its merge
resolution is what dropped the `sdk.py:22127` row this file now restores, so it is cited
here as history rather than as a live conflict. It is deleted rather than re-cut, and the
arms that existed only to grade it went with it.

⛔ Row B2 also names the arms grading SENTENCES in
`docs/epics/2026-11-04-7949-extractor-v4-capstone/05-verify.md`, so exactly one arm over a
surviving document is retired here with them:
`test_the_13102_addendum_states_the_consume_pair_at_this_head`. That document is the `#7949`
bundle's, and its sentence-pins are B4's work, not this file's — say it plainly rather than
pretending every retired arm graded a document that no longer exists.

⚠️ RETIRED ARMS THAT DO **NOT** GRADE THE DELETED DOCUMENT ARE NOT RETIRED BY B2, and this
file had to be told that by a fresh reviewer (round 4). Two families were restored after
being dropped with the apparatus, because their subjects survive:

- **The token-span arm and its four controls.** They grade `_PINS` — the table this cut keeps
  — not the deleted document's prose. `_rows_outside_their_token` refuses a row that pins one
  address while grading another, which is the shape that shipped green once
  (`":37534`"` grading 37547) and which the content arm alone cannot see.
- **The `#7949` bundle cross-file arm** (`test_the_epic_bundles_i7_prose_cites_the_range_...`).
  Its subjects are `04-plan.md` and `tests/test_7949_capstone_measure.py`, both surviving; it
  needs no `_AUDIT` row and no pin, and it was green at this head.

A cut is scoped by what it deletes, not by where the code happened to sit.

⛔ AND TWO `_PINS`-GRADING ARMS WERE DROPPED WITHOUT REPLACEMENT, which round 4 did not say
and round 6 caught. `test_a_def_range_pin_ends_on_the_functions_own_last_line` and
`test_a_row_that_claims_the_COUNT_leg_pins_a_line_that_aggregates` both scan `_PINS`, so their
SUBJECT survives — but their population does not: measured against this head's 21 rows, the
`def`-anchored range pins are **0** and the `COUNT`-claiming rows are **0** (every such row lived
in the deleted document), and both arms carry a non-vacuity floor (`assert checked`) that would
red on an empty population. So they could not survive verbatim, and re-pointing them at a
population that does not exist would be a gate vouching for a claim it never read. Recorded here
rather than dropped silently, because "an arm vanished and nobody said why" is the next
reviewer's whole problem.

⚠️ ONE CROSS-DOCUMENT ARM IS **NOT** RETIRED: it grades two SURVIVING documents
(`docs/00_index.md` and `docs/architecture/ENTITY-VERDICT-BANDS.md`), it is named by neither
B2 nor B4, and no `_PINS` row can replace it (see its docstring below).

What is left is the generic instrument plus the rows for the documents that remain.

A row is added ONLY for a site a real correction touched. An anti-shrink arm below keeps
the document set and the row count honest, so a row cannot be dropped to make a suite pass.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_SUBSTRATE = "docs/architecture/SUBSTRATE-REBUILD-MAP.md"
_M3_BRIEF = "docs/research/2026-11-13-12298-m3-fts-leg/research-brief.md"
#: The architecture doc `_M3_BRIEF` §6 quotes. Its §6.2 had been cited at `:247`/`:268` — the
#: PRE-today layout — while §6.2 starts at `:306` and the two quoted sentences sit at `:315`/`:336`.
#: Nothing redded on the mis-cite (this file pinned only the brief's `search_engine.py` rows), so the
#: two rows below close that class for the pair (PR #14737 final review, P3).
_ARCH = "docs/architecture/SEARCH-ARCHITECTURE.md"
_CENSUS = "docs/evidence/13083-capability-census/README.md"
_EVIDENCE = "docs/architecture/ENTITY-VERDICT-BANDS.md"
_INDEX = "docs/00_index.md"
_SE = "tortoise/search_engine.py"
_CP = "tortoise/cache_projection.py"
_SDK = "tortoise/sdk.py"
_MCP = "tortoise/mcp_server.py"
_LIVE = "tortoise/live.py"
#: `#14087` review round 7: `00_index.md`'s entity-verdict row points at this file's `:43` in the
#: PRESENT tense ("the bullet is `entity_verdict.py:43`"), so the address is head-relative.
_EV = "tortoise/entity_verdict.py"
_HB = "tortoise/hosted_backup.py"
_PROJ_INIT = "tortoise/projection/__init__.py"
_TEST_INDEXES = "tests/test_indexes.py"
#: `#13854`'s vector-index-parity plan. Its reader table cites `hosted_backup.py:2763` for
#: `_index_has_is_operator()`.
_PLAN_4997 = "docs/plans/2026-09-25-4997-vector-index-parity.md"
#: `#11609` lane P12's retention record for the ONE door the batch left live (`tortoise_ingest`).
#: It carried THREE unpinned `file:line` cites and went stale by the commit that wrote it, which is
#: why its rows carry pins now.
_BLOCKERS = "docs/architecture/11609-STRUCTURAL-BLOCKERS.md"

#: (document, cite token the document must still carry, target file, 1-based line, fragment at that line)
_PINS: tuple[tuple[str, str, str, int, str], ...] = (
    # ⛔ EVERY `sdk.py` ROW HERE MOVED AGAIN AT #15108 (fix/14924-provenance-guard), together
    # and for ONE cause, and in TWO bands: that PR inserts 28 lines just after
    # `_GRAPH_BACKENDS` (the `CONSTRAINT_LABEL_PREFIX` block and
    # `is_constraint_provenance_label`), and replaces ONE line — `if label not in declared:` —
    # with 13 (the narrowed `undeclared_relation` exemption), i.e. `+12`. So every address in
    # the band BELOW that replaced line rotates `+28` and every address ABOVE it rotates
    # `+28+12 = +40`, which is `main`'s `#15108` (`33a6e2739a798`) whole insert — this branch inserts NOTHING into
    # `tortoise/sdk.py` (`git diff --numstat origin/main...HEAD -- tortoise/sdk.py` prints nothing).
    # ⛔ NO ABSOLUTE LINE NUMBER IS TYPED HERE, and that is deliberate: two earlier cuts of this
    # note did type them and BOTH were refuted within a merge — one said `+57` and blamed 13
    # lines of "inherited staleness", the next said `+44` and blamed 4, because each added a
    # shift `main` had already made BEFORE this branch's base to a base→HEAD rotation. Read the
    # two numbers from the commands instead: `git show <base>:tortoise/sdk.py | wc -l` against
    # `wc -l < tortoise/sdk.py` gives the net insert, and
    # `git show <base>:tests/test_12184_shifted_cites.py | grep -oE '_SDK, 3[78][0-9]{3}'`
    # against this table's own pins gives the upper-band rotation.
    # ⛔ THE TWO BANDS ARE THE POINT: a single flat shift would have left every row in the upper
    # band 12 lines short, and `SUBSTRATE-REBUILD-MAP.md`'s seven rows all live there. Every
    # upper-band row below moved by the SAME one amount, which is why they are graded as a
    # block: if one of them disagrees with its neighbours, the rotation was applied twice or to
    # the wrong band. Re-derived
    # by CONTENT at this head — each pinned fragment was grepped in `tortoise/sdk.py` and the pin
    # re-anchored on the line that carries it; the offsets above are the EXPLANATION, not the
    # method. The documents and this table moved TOGETHER, as every rotation here has.
    # --- docs/architecture/SUBSTRATE-REBUILD-MAP.md §5's move list (the #11682 corpus-join block)
    # ⛔ THEN THE SAME ROWS ROTATED +39 AT #11609 LANE P12, together and for ONE cause:
    # archiving `tortoise_query` moved its #13034 terminal-status predicate INTO
    # `TortoiseSDK.search_knowledge`'s `tag=` arm (`+26` at `:31245`, `+13` at `:31282`, so every
    # address ABOVE the last insert `:31328` rotates `+39`), which is
    # ABOVE every row here. ⛔ `#14943`'s `+129` net (`196` added / `67` removed) is ALREADY in
    # the base this table was cut against (`f0753381ca` is an ancestor of the base), so it is
    # NOT a second rotation to add — `38201` → `38240` is the `+39` ALONE (measured at base and
    # head for every row). The addresses that ROTATION produced were
    # `38240` / `38282` / `37740` / `37771` / `38220` / `38239` / `38260` — that head's, not this
    # one's: all seven have moved since (the `#15117` `+13` among the moves), so the LIVE values are
    # the rows below and never this list. The document and this table moved TOGETHER. Each pinned
    # fragment was grepped in `tortoise/sdk.py` and the pin re-anchored on the line that carries it —
    # never by arithmetic.
    # ⛔ EVERY `sdk.py` ROW BELOW MOVED +1 AT #14592, together and for ONE cause: that
    # branch's `_get_entity` label-set hunk adds one line above these addresses, so the
    # whole rotation is +1 and a per-row re-point would be nine chances to leave one
    # behind. Re-derived by CONTENT at the #14592 head (not by adding 1 to the old
    # number): each pinned fragment was grepped in `tortoise/sdk.py` and the pin was
    # re-anchored on the line that carries it.
    # ⛔ THE TWO `search_engine.py` ROWS MOVED +4 AT #14721: that branch adds four lines to
    # `tortoise/search_engine.py` at `:2034` (the `superseded_by` provenance keys on
    # `SearchResult`), above this block, so the whole pair rotates together —
    # `3508`→`3512` (the `:Document` line) and `3506`→`3510` (the block opener). Re-derived by
    # CONTENT at this head, not by arithmetic: each fragment was grepped in the file and the
    # pin re-anchored on the line that carries it.
    # ⛔ …AND +22 AGAIN AT #14796 (review round 8): `SearchResult` gained the two POSITION
    # fields (`is_closed`/`pipeline_slot`) and `to_dict()` their additive emit, all above this
    # block — `3512`→`3534` and `3510`→`3532`. Every `search_engine.py` row below `:2100` rotates
    # with it (`2791`→`2813`, `2949`→`2971`, `3142`→`3164`, `4997`→`5019`, `5078`→`5100`), because
    # an insert above a pin moves every pin under it. Re-derived by CONTENT (each fragment
    # grepped, the pin re-anchored on the line that carries it), never by adding a constant.
    # ⛔ AND +7 MORE IN THE SAME ROUND, when the round-8 comment corrections were written into the
    # two `SearchResult` blocks above — EVERY row rotates a further +7 (`3534`→`3544`,
    # `3532`→`3542`, `2813`→`2823`, `2971`→`2981`, `3164`→`3174`, `5019`→`5029`, `5100`→`5110`), so
    # the total over `5fc92e3` is **+29** and the two paragraphs above are the record of the
    # intermediate trees, not a description of this one. Re-grepped per row at this tree.
    (_SUBSTRATE, "tortoise/search_engine.py:3544", _SE, 3544, "``:Source``/``:Document`` row must not contribute"),
    (_SUBSTRATE, "`:3542`", _SE, 3542, "# #11682: the corpus join is PER FAMILY"),
    # ⛔ The two `:Document` addresses §5's #12915 move names had NO pin, and that is how BOTH shipped
    # one line high — `:37143`/`:37185` are the `:Source` lines of those two docstrings, so the cites
    # pointed a reader just OUTSIDE the set §5 censuses (§5 counts `git grep -n` lines carrying
    # `:Document`; `grep -nF 'D10: a document is a ``:Source``, not a'` returns the line ABOVE the
    # `:Document` one, which is how the +35-instead-of-+36 arithmetic was introduced and never caught).
    # Pinned by CONTENT on the line that carries `:Document`, so the next re-measure by that phrase reds.
    # ⛔ AND THE WHOLE BLOCK BELOW ROTATED +51 AT #15076/#15109 — THREE causes, re-measured at the
    # merged head. `main` carried +13 un-repaired (`#15117`'s `sdk.py` additions; the required
    # `test (a)` shard was red on `main` for exactly that) and #15142 has since re-derived it; the
    # merge added +4 more (`#15136`'s insert at `sdk.py:1230`); and this branch added 34 at the head that reading was taken at, by defining
    # `_whole_limit` above `class TortoiseSDK` — a function `main` owns now (`c54317769ed51`, `#15109`) at `sdk.py:14315`, above the class at `:14324` — which invalidates every `sdk.py:<line>` cite below
    # it. Re-derived BY CONTENT at this head (each fragment grepped in `tortoise/sdk.py` and the pin
    # re-anchored on the line that carries it), never by adding a constant: 38264→38315,
    # 38306→38357, 37764→37815, 37795→37846, 38244→38295, 38263→38314, 38284→38335.
    # ⛔ THEN THE WHOLE BLOCK ROTATED AT `#15158` (`8b19a3887b`, the `sdk.py` `+88/−8` fold whose
    # hunks sit at `:31909` / `:31923` / `:31964` AT THAT COMMIT — above every §5 / `write_knowledge_batch`
    # address here, and below the sdk.py rows `#15158` therefore did NOT move: `_INDEX`'s
    # `"stats": _capture_stats_with_step_witness(` row, which `main`'s `#15108` (`33a6e2739a798`) `+28` then moved to
    # `:22434` (now `:22545` after `#15245`'s `+111`), and `list_knowledge`'s row, which reads `:31704` here) and again by those same `#15108`
    # `sdk.py` inserts (`:14259` `+28`, `:29580` `+12`), so the block is `+120` in all. Re-derived BY
    # CONTENT at this head, each fragment grepped in `tortoise/sdk.py` and the pin re-anchored on the
    # line that carries it — which is why no CONSTANT is written in place of these values, each of
    # which was read: 38315→38435, 38357→38477, 37815→37935, 37846→37966,
    # 38295→38415, 38314→38434, 38335→38455, 35959→36079.
    # ⛔ AND ONCE MORE AT `#15144`, whose `sdk.py` insert moved this whole block: re-derived BY
    # CONTENT at that head, fragment by fragment — 38315-era values to the pair this table now
    # carries — and ⛔ NO CONSTANT was carried, because that fold's deltas are NON-UNIFORM
    # (`+197` across the 38k block, `+131` down at `write_knowledge_batch`), so a single offset
    # would have been wrong for one of the two groups. The rows above are that head's.
    # The `:38743`/`:38785` pair is the ONE place the fragment repeats (` ``:Document`` node).` occurs
    # twice, in `record_decision` then in `_file_human_approval`), so those two numbers are separated by
    # ORDER — the same order these rows state — not by a distinct fragment.
    # ⛔ The SAME sentence pair carries a SECOND number that nothing graded: §5's `:38024` (since fixed
    # to `:38025`) was the `:Source` line above the second `:Document` line, so the pair was one high on
    # one side while every neighbouring row stayed green — the file's own "green pins over a wrong
    # sentence" shape. The row below grades the pair AS A PAIR (its token spans both the owner and the
    # number), because two unpinned mentions in one sentence is how the first one survived review.
    # ⛔ And §5's #11928 move names `tortoise/live.py` with NO row at all, which is how the cites drifted
    # +58 past a re-point that was correct when it was written (`:1313,1323` -> `:1371,1381`).
    (_SUBSTRATE, 'tortoise/live.py:1390', _LIVE, 1390, "``epistemic_disjunction``. A ``:Document``/``:Source`` kind read through"),
    # ⚠️ AND THE SECOND HALF GETS ITS OWN ROW. Two cites in one sentence is how the `:38024` defect
    # survived: one number graded, its neighbour read by nothing. Here the document ALSO names the two
    # lines separately (the clearest prose for a reader), and each half is pinned on its own line so a
    # later re-point of `:1400` alone reds on the row that grades it, not on a neighbour's.
    (_SUBSTRATE, '`:1400`', _LIVE, 1400, ":data:`KIND_PROPERTIES` for the scope and for what a ``:Document``/"),
    # ⛔ The same parenthesis makes a NEGATIVE claim about two `sdk.py` addresses ("neither naming
    # `:Document`") and both were stale by +357 / +148 while the sentence asserted they had been
    # "re-measured at this head" (`:37126` -> `:37483`, `:37366` -> `:37514`). A negative claim is not
    # weaker than a positive one: a reader sent to the wrong line cannot check it at all.
    # ⛔ Review cycle 2 (P1): these were RE-POINTED and left with no content pin, so a one-line
    # regression shipped green — MEASURED by mutating each destination by one line and watching the
    # whole suite stay at `31 passed`. A re-point nobody grades is the `#13854` class this file exists for.
    # ⛔ ADOPTED at the `origin/main` rebase (`#14416`'s fold): `main` added this row for the `:Source`
    # line BETWEEN the two `opening` defs, after a merge resurrected the `+21`-era siblings
    # (`(opening :37548` = a kwarg line) while the two graded headlines stayed right — green pins over
    # a wrong sentence (`#14038` review, cycle 2). It grades a SURVIVING document, so this cut keeps
    # it: only the `_AUDIT` rows go. Re-verified by content at the rebased head, not carried.
    # ⛔ CYCLE 4 (P3) — TWO figures in this paragraph are ones a reader can grep and no row
    # graded. The `:Document` line itself is the one the merge LEFT BEHIND while shifting the
    # four numbers around it (`:38317` where the tree reads `:38321`), and rewriting it back
    # redded nothing: its anchors above are token-pinned on `:38320`/`opening :38301`, never on
    # the `:Document` word. The `mcp_server.py` retirement prose DID move on this branch: it is
    # re-pointed here by CONTENT (see the `#15348` note below), not by offset. One row each.
    (_SUBSTRATE, '`:Document` retirement prose is at `:4676`', _MCP, 4676, "D10 retires :Document"),
    # ⛔ RESTORED BY THE `origin/main` `8b19a388` MERGE, re-derived by content at the merged tree.
    # The conflict resolution re-pointed the DOCUMENT's figures and left these rows pointing at the
    # numbers it had just replaced, so the resolution pass dropped them as "gone" — which is exactly
    # the uncovered-claim shape this file exists to refuse: the sentence was re-derived and the pin
    # that grades it was deleted, so a WRONG figure could then ship green. Each row below was
    # re-measured at the merged `sdk.py` (`grep -n` on the fragment in the last field), not carried.
    # ⛔ RE-ANCHORED ONCE MORE AT `#15245` (`928ba823dd84`): its `tortoise/sdk.py` change is
    # `+111 / −0` (four hunks, the largest at `:11650`), so every address below line 11650 rotted by
    # exactly `+111`. Re-derived BY CONTENT, fragment by fragment (`grep -n` on the last field at
    # this head), not by adding the offset: each row below is the line that carries its fragment.
    (_SUBSTRATE, 'opening `:38723`', _SDK, 38723,
     "def record_decision(self, approver_id: str, artifact_id: str,"),
    (_SUBSTRATE, '`:38742` is the `:Source` line', _SDK, 38742,
     "D10: a document is a ``:Source``, not a"),
    (_SUBSTRATE, 'docstring lines are `:38743`', _SDK, 38743, "``:Document`` node)."),
    (_SUBSTRATE, 'opening `:38763`', _SDK, 38763,
     "def _file_human_approval(self, approver_id: str, artifact_id: str,"),
    (_SUBSTRATE, "`_file_human_approval`'s `:38785`", _SDK, 38785, "``:Document`` node)."),
    (_SUBSTRATE, '`sdk.py:38243` is a', _SDK, 38243,
     "`[a, a, b]` was answered with the `[a, b, b]` operator"),
    (_SUBSTRATE, '`:38274`', _SDK, 38274, 'conds.append("o.label IS NULL")'),
    (_INDEX, 'sdk.py:22545', _SDK, 22545, '"stats": _capture_stats_with_step_witness('),
    # --- docs/research/2026-11-13-12298-m3-fts-leg/research-brief.md
    # ⛔ ALL FOUR MOVED +4 AT #14721 (its `tortoise/search_engine.py` hunk at `:2034` is above every
    # one of them) — re-derived by CONTENT at this head, fragment by fragment, not by arithmetic.
    # ⛔ THEN +29 AT #14796 ROUND 8: +22 for F1's two `SearchResult` fields and their `to_dict()`
    # emit, then +7 for that round's comment corrections in the same two blocks — this table and
    # §1 of the brief must move TOGETHER, and both name `2981`/`2823`/`5110`/`5029` here.
    (_M3_BRIEF, "tortoise/search_engine.py:2981", _SE, 2981, "def run_fts_query"),
    (_M3_BRIEF, "search_engine.py:2823", _SE, 2823, "def recency_tie_clause"),
    # ⛔ THEN +144 AT #15326 (`#13911`): the dense leg's INDEX branch gained the
    # `collect`/`UNWIND` window measurement in `_sig_cypher` (plus `_query_window`,
    # `_window_size` and the widening loop) — +104 — and its review round 1 added the
    # guard that keeps the window when a widened attempt fails — a further +24, plus a further +16 for the review rounds that guarded the widened attempt and pinned the loop. All
    # ABOVE `rrf_fusion`, so the two rows below rotate together — `5110`→`5254` and
    # `5029`→`5173`. Re-derived by CONTENT at the FINAL head (each fragment grepped in
    # the file, the pin re-anchored on the line that carries it), never by adding a
    # constant — the first pass of this very round re-derived them EARLY, against a
    # file the guard then moved again, and the pin redded for it.
    (_M3_BRIEF, "tortoise/search_engine.py:5254", _SE, 5254, "for rank, (pid, _score) in enumerate(ranked)"),
    (_M3_BRIEF, "`search_engine.py:5173`", _SE, 5173, "def rrf_fusion("),
    # ⛔ AND THE ROW'S CYPHER RANGE WAS GRADED BY NOTHING (#15142 review round 3, P2). The `the leg`
    # row states TWO addresses — `run_fts_query` at `:2981` and "Cypher at `:3193-3202`" — and only
    # the first had a row above. `#15136`'s `search_engine.py` hunks moved both, so the range was
    # re-pointed here and read by nothing: the same "one number graded, its neighbour read by
    # nothing" shape this file's `:38024` note describes. Pinned on the range's FIRST line, which is
    # the `CALL` the row itself quotes, so the next insert above it reds instead of shipping.
    (_M3_BRIEF, "`:3193-3202`", _SE, 3193, "CALL db.idx.fulltext.queryNodes("),
    # ⛔ The brief's §6.2 pair was cited as `:247`/`:268` — BOTH point EARLIER, into §3 (which spans
    # `:222`-`:271`: the `jsonb` cost bullet, then a walk-seeds bullet's §1.5 headroom tail; §6.1
    # opens at `:294`, §6.2 at `:306`) — while the
    # sentences it quotes are at `:315` ("…is *unmeasured* — that is what M3's score distributions
    # are for") and `:336` ("the text index **stays** until **M3** measures …"). `#14721`'s conflict
    # resolution on this file was merged with a message claiming every cite re-verified; these two were
    # not. Pinned on the sentence each cite names, so the next layout change reds instead of shipping.
    (_M3_BRIEF, '(`:315` "how far our hosted leg sits from that baseline', _ARCH, 315,
     "leg sits from that baseline is *unmeasured*"),
    (_M3_BRIEF, '`:336` "the text index **stays** until **M3** measures', _ARCH, 336,
     "the text index **stays** until **M3** measures"),
    # --- docs/architecture/ENTITY-VERDICT-BANDS.md — the D-1 row "the retrieval filter is status-only"
    # ⚠️ This row is a SECOND false correction, of the same class this file exists for. The document
    # cited `search_engine.py:2973-2997`; other PRs' inserts had already moved the status filter to
    # `:3020` on `origin/main`, so the cite was ~44 lines stale BEFORE the branch's own `+3`. Adding the
    # `+3` therefore preserved the staleness while reading as a correction, and `2976-3000` is the
    # `build_or_query` byte-identity comment block, not the filter. The pin below is anchored on the line
    # that IS the filter, so the next offset-only edit reds instead of shipping.
    # ⛔ AND +4 AGAIN AT #14721, for the same single cause as the four `_M3_BRIEF` rows above.
    (_EVIDENCE, "search_engine.py:3174-3189", _SE, 3174, "if label in _STATUS_FILTERED_LABELS"),
    # ⛔ AND THE ROW'S SECOND NUMBER WAS GRADED BY NOTHING (#15142 review round 2, P2). The sentence
    # above states two addresses — the range, and `_STATUS_FILTERED_LABELS`'s own declaration at
    # `:148` — and only the range had a row. `#15136`'s first hunk is `@@ -5,6 +5,7 @@`, ONE line
    # (`import contextlib`) at the top of the file, so everything below it (including this declaration,
    # which sits far above
    # the `+3` block) moved `+1` on its own, and the `:148` was left pointing at the COMMENT TAIL
    # `#: added HERE too, or its terminal nodes stay search-visible.` MEASURED at this head:
    # `grep -n '_STATUS_FILTERED_LABELS: tuple' tortoise/search_engine.py` -> `149:`.
    (_EVIDENCE, "`_STATUS_FILTERED_LABELS`, `:149`", _SE, 149, "_STATUS_FILTERED_LABELS: tuple"),
    # --- docs/evidence/13083-capability-census/README.md
    (_CENSUS, "cache_projection.py:2776", _CP, 2776, "tail_denied = forbidden | {"),
    # --- docs/00_index.md — its entity-verdict row carries a SECOND present-tense this-head address
    # (`entity_verdict.py:43`) besides the pinned `sdk.py:29239`; the neighbour was unpinned, so a
    # rotation of `entity_verdict.py` under that cite would have moved it silently.
    (_INDEX, "`entity_verdict.py:43`", _EV, 43, "writing `dedup_reviewed='link'` is worse than inert"),
    # ⛔ AND THIS PR'S OWN `#2684` RE-POINT WAS GRADED BY NOTHING (#15142 review round 3, P2). The
    # `#2684 (Slice B)` row re-points the value-free refusal `extractor_v2.py:6022-6023` ->
    # `:6049-6050`, and no row named either number, so the next insert above `extractor_v2.py:6049`
    # would have re-staled the cite with nothing red — the exact class this table exists to close,
    # and the reason this branch added rows for `list_knowledge` and the `mcp_server.py` pair. Pinned
    # on the refusal statement the row quotes, re-derived by CONTENT at this head.
    # ⛔ AND IT MOVED AGAIN at `#14691`'s CUMULATIVE net insertions (`74cd504f68`), `+112` carrying it
    # `:6049-6050` -> `:6161-6162` — the move this PR exists to record. The five commits,
    # `fb509ff8dd` (+7), `0b3c359719` (+85), `fc0f7132c8` (+2), `79a5ba8207` (+15), `447389efef` (+3),
    # each measured against its FIRST PARENT — `9715181c7d` and the merge `03ece9f3bf` each measure
    # `+0`, because the anchor was already at that height when they landed; naming them would have
    # been a false provenance record. Re-derived BY CONTENT, never by adding 112:
    # `grep -n 'if not _carries_value(content, quote):' tortoise/extractor_v2.py`. The document's row
    # and this token move TOGETHER, so a re-point of one alone reds. Main's own `#15326` note says
    # the same end state (re-derived, never offset): the refusal sits at `:6161-6162`.
    (_INDEX, "`extractor_v2.py:6161-6162`", "tortoise/extractor_v2.py", 6161,
     "if not _carries_value(content, quote):"),
    # ⛔ These three rows spell their document path LITERALLY, not through a constant — so a
    # mechanical re-cut keyed on the constants (how this file's audit rows were removed on
    # 2026-11-23) drops them from a handful of rows to `0` while the documents still carry the
    # tokens and still hold. They are the SAME `sdk.py` pair `00_index.md` and
    # `ENTITY-VERDICT-BANDS.md` each cite, plus the merge call below it; re-resolved at this head
    # before being restored, not assumed.
    ("docs/00_index.md", '`sdk.py:29239` at this head', _SDK, 29239, "WHERE n.dedup_candidate = true AND n.dedup_reviewed IS NULL"),
    ("docs/architecture/ENTITY-VERDICT-BANDS.md", '(`sdk.py:29239`), so any non-NULL', _SDK, 29239, "WHERE n.dedup_candidate = true AND n.dedup_reviewed IS NULL"),
    ("docs/architecture/ENTITY-VERDICT-BANDS.md", 'called at `sdk.py:29603`', _SDK, 29603, "result = apply_entity_merge("),
    # --- tortoise/entity_verdict.py — the THIRD address for that same D-1 filter line, and the one
    # `docs/00_index.md:124` hands the reader ("the bullet is `entity_verdict.py:43`"). It carried
    # `sdk.py:28635`, which names the filter at NO head measured here: `28870` on the revision BEFORE
    # this branch's base (`8cc534c11bdb`), and `28907` at the base this branch is cut from
    # (`origin/main` `f0753381ca09`) — the move is `#14943`'s `+196/-67` on `sdk.py` — while at THIS
    # head it reads `29239` (`grep -n 'dedup_reviewed IS NULL' tortoise/sdk.py` — one line, the
    # filter), which is `+332` from `28907` (`+90` to `28997` before `#15144`, then that fold's `+131`, then `#15245`'s `+111`).
    # ⛔ The components this clause used to sum — `main`'s `+24`
    # advance after that base, `main`'s `#15108` (`33a6e2739a798`) `+28` block, `main`'s `+4` comment insert, i.e. `+56` — are
    # what that `+90` comprised; the remaining `+34` arrived with `main`'s later landings, which is why the
    # figure is read at the head being merged rather than summed. So it was stale on that
    # base already, and following the
    # index chain landed inside `_belief_timeline` at every head measured here: at `8cc534c11bdb`'s
    # `:28635` that line is `# CORRECTS chain so the timeline keeps the outdated belief (#1080)`, and at
    # this head's `:28915` reads `company to a topic's name appended its decisions to that topic's`
    # (the id-less-stub comment sits at `:28967`), so what the reader lands in is not the filter either. Same file, a function the
    # cite's own sentence is not about.
    # Corrected in the same commit that re-points its two siblings; pinned here for the reason the rows
    # above exist — a re-pointed cite with no row reds nothing and ships green.
    # ⛔ AND THE SAME FILE'S SECOND `sdk.py` ADDRESS, three paragraphs down: the merge verb's own
    # survivor-rejection sentence cited `sdk.py:28759`, which at this head (`:29091`) is a line of
    # `_dedup_content_candidates`'s docstring about `fold_allowed` (the pre-merge base's `:28759`,
    # `f0753381ca09^`, was `# Tier 1: hash vs existing decisions`, `:28796` at `f0753381ca09` and `:29128` here — never `origin/main`'s).
    # The statement that HONOURS a named survivor is
    # `if not rejected or str(pair["survivor_id"]) in rejected:` inside `_approve_entity_merge`, and it
    # is graded here by content so the pair of cites in this file cannot rot apart again.
    # ⛔ RE-DERIVED BY THE `origin/main` `8b19a388` MERGE, not carried: both sides of that
    # conflict were stale at the merged tree — this branch read `sdk.py:28963`/`:29322` and `main`
    # read `:28969`/`:29328` — because the merge adds `main`'s `_whole_limit` block below this
    # branch's `+28`, and neither side's arithmetic survives it. Measured by content at the merged
    # file: `29239` and `29598`. These rows were dropped by the conflict resolution; they are
    # restored here, because a file the declared-set assertion names must carry its own rows.
    (_EV, "`sdk.py:29239`", _SDK, 29239,
     'WHERE n.dedup_candidate = true AND n.dedup_reviewed IS NULL '),
    (_EV, "`sdk.py:29598`", _SDK, 29598,
     'if not rejected or str(pair["survivor_id"]) in rejected:'),
    # --- docs/plans/2026-09-25-4997-vector-index-parity.md — the reader table cites
    # `hosted_backup.py:2763` for `_index_has_is_operator()`, and that document had NO pin at all,
    # so nothing would have reddened the next rotation of it. ⛔ RE-DERIVED BY CONTENT at the
    # `#14560` head (`2683` on `main` → `2732` here, +11 from that PR's `hosted_backup.py` hunk and
    # +38 from the `#14560` review-F5 hold's docblock and prose): an offset-only edit would have
    # carried the cite TWO shifts' worth of staleness while reading as a correction.
    # ⛔ AND IT MOVED AGAIN as the `#15352` security series landed on `main` (`2732` → `2763`,
    # `+31`): `0225d6ae2a2f` (+18), `e5a36f6fa36d` (+3), `6fe6f79945f3` (+10), each measured
    # against its FIRST PARENT and summing to the observed `+31`. Re-derived BY CONTENT, never by
    # adding 31: `grep -n 'def _index_has_is_operator() -> bool:' tortoise/hosted_backup.py` ->
    # 2763 (the only `def`; `:2826`/`:2851` are call sites). The document's row and this token
    # move TOGETHER, so a re-point of one alone reds the other arm.
    (_PLAN_4997, "tortoise/hosted_backup.py:2763", _HB, 2763, "def _index_has_is_operator() -> bool:"),
    # ⛔ The other two rows of that plan's reader table were re-pointed in the same correction.
    # ⚠️ NOT because a commit moved those files — `git diff --stat <merge-base> HEAD --
    # tortoise/projection/__init__.py tests/test_indexes.py` is EMPTY in this PR's window, and no
    # `#15352` commit touches either (measured 2026-12-05; an earlier revision of this comment
    # claimed the series "moved" them, which the measurement refutes). The cites were stale from
    # AUTHORING — `:22445` stopped five lines before the `index_catalogue_has_field(` call it
    # names, and `95-101` ended mid-comment in a 95-111 function. This file's rule — "every
    # re-point carries a content pin" — applies to them as well, and the table above is exactly
    # where they would rot silently otherwise.
    (_PLAN_4997, "tortoise/projection/__init__.py:22427-22450", _PROJ_INIT, 22427,
     "# ── Embedded repair: drop stale composite Point indexes (#522) ──"),
    (_PLAN_4997, "tests/test_indexes.py:95-111", _TEST_INDEXES, 95,
     "def _range_indexes(proj):"),
    # --- docs/evidence/13083-capability-census/README.md — the PROBE's two `file:line` cites.
    # ⛔ Added 2026-11-23: deleting the census document rewrote `probe_shape_bytes.py`'s docstring,
    # which was one line SHORTER than the rewrite, so both of the README's cites into that file
    # landed one line high (`:286`/`:195` -> `:287`/`:196`) and nothing red — the sweep in
    # `test_docs_citation_refs.py` is presence-only, so a shift onto a different non-blank line
    # stays green. That is this file's whole defect class, so the re-point carries a content pin.
    (_CENSUS, "`probe_shape_bytes.py:287`", "docs/evidence/13083-capability-census/probe_shape_bytes.py",
     287, 'sdk._create_point("statement", "the shape census claim"'),
    (_CENSUS, "`probe_shape_bytes.py:196`", "docs/evidence/13083-capability-census/probe_shape_bytes.py",
     196, "MATCH (n) DETACH DELETE n"),
    # --- docs/architecture/11609-STRUCTURAL-BLOCKERS.md — the `tortoise_ingest` retention record.
    # ⛔ Added because that paragraph's pins were UNGUARDED: the `curate_graph.py:1760`/`:1087` pair
    # was stale at the head that wrote it (the construction is `:1771`, `_live_call_tool` is
    # `:1098`), and the `sdk.py:35847` cite beside them had already been re-pointed once by a review
    # round WITHOUT a pin, so nothing would red on the next rotation — the exact class this file
    # exists to catch. Re-derived BY CONTENT at this head.
    # ⛔ RE-DERIVED IN #14919, because the paragraph these rows pinned was REWRITTEN by the
    # change that cleared it: the retention record became the CLEARED record, and the caller
    # it described moved from the MCP door (`_live_call_tool` → `tortoise.mcp_client`) onto
    # the REST route. Deleting the rows would have been the one move this file forbids — a
    # re-pointed cite must keep a content pin — so all three were re-derived BY CONTENT at
    # this head. ⛔ The `sdk.py` address is main's `#15158` fold (`+80`), re-derived BY
    # CONTENT here rather than by adding the constant: `36321` is where the fragment lives — `main`'s
    # `#15108` moved it off the `36039` this lane first pinned, so the number here follows the
    # def, not a constant.
    (_BLOCKERS, "`tools/curate_graph.py:1870`", "tools/curate_graph.py", 1870,
     "writer=C.IngestWriter(_live_write_bundle),"),
    (_BLOCKERS, "`tools/curate_graph.py:1202`", "tools/curate_graph.py", 1202,
     "def _live_write_bundle("),
    (_BLOCKERS, "`TortoiseSDK.write_knowledge_batch`\n   (`sdk.py:36321`)", _SDK, 36321,
     "def write_knowledge_batch(self, bundle: dict"),
    # ⛔ A SECOND cite in that same document, uncovered until now: the container section's
    # `TortoiseSDK.list_knowledge` row named `sdk.py:30305`, which is NOT that method at any head
    # measured here — `#15142` re-pointed it to `:31388`, which IS `def list_knowledge(` at that
    # head, and THIS tree carries it further still — the `+28` `main`'s `#15108` (`33a6e2739a798`) inserted plus `main`'s
    # `_whole_limit` block (`c54317769ed51`, `#15109`) put the def at `:31704` (`grep -n 'def list_knowledge(self, kind: str =
    # "claim", *,'` at this head),
    # so the row is pinned there. Pinned by content so the next re-point reds instead of shipping.
    (_BLOCKERS, "`TortoiseSDK.list_knowledge` (`sdk.py:31704`)", _SDK, 31704,
     'def list_knowledge(self, kind: str = "claim", *,'),
    # ⛔ AND THE PAIR `#15142` RE-POINTED IN §5 HAD NO PIN EITHER (`#15142` review round 2, P2):
    # the `mcp_server.py:4549`/`:4657` pair was re-pointed to `:4548`/`:4656` in the document AND in
    # its second copy (`tests/test_substrate_map.py`), and NOTHING graded it — the exact
    # "re-point nobody grades ships green" shape this file exists for, and the same commit added a
    # row for `list_knowledge` for that reason. Each token below occurs exactly once in the
    # document, so the uniqueness arm accepts them.
    # ⛔ AND IT MOVED AGAIN at `#14919` (`c4578a88f9`): the archive's RESTORE DEPENDENCIES
    # (`INGEST_GRANULARITIES`, `INGEST_PROMOTION_POLICIES`, `_first_non_draft_status`, imported at
    # the top of `mcp_server.py` so the frozen b13-last-door handler still resolves) added eleven
    # lines above both anchors, so the pair became `:4559`/`:4667`. Re-derived BY CONTENT
    # (`grep -n '# prop named "error" must not suppress the onboarding observation.'` and
    # `grep -n 'D10 retires :Document —' tortoise/mcp_server.py`), never by an offset — which is
    # why THIS row is edited together with the document: the token is what the uniqueness arm
    # matches, so re-pointing the document alone reds here (`0x, not 1x`).
    # ⛔ AND AGAIN at #15326: the merges between that cut and this head moved both anchors by one
    # line, so the pair is `:4560`/`:4668`. Same re-derivation, same rule — document and row
    # re-pointed together, by CONTENT.
    # ⛔ AND ONCE MORE at `#15348`: its `tortoise/mcp_server.py` change `9b4e18787d153`
    # (+12/−4, net `+8`) moved both anchors, so the pair is `:4568`/`:4676`. Both of the last
    # two moves are `main`'s, not this branch's — this branch changes no `mcp_server.py` line at
    # all. The `+1` the `#15326` note above records as "the merges between that cut and this
    # head" is `#15311`'s landing (`f234aa32d3`, `+17/−16`, merged at `8893cfacc4`). Re-derived
    # by CONTENT (`grep -n '# prop named "error" must not suppress the onboarding observation.'` and
    # `grep -n 'D10 retires :Document —' tortoise/mcp_server.py`), never by an offset — and the
    # doc rows in `docs/architecture/SUBSTRATE-REBUILD-MAP.md` are re-pointed in the SAME change,
    # because the token is what the uniqueness arm matches.
    (_SUBSTRATE, 'mcp_server.py:4568', "tortoise/mcp_server.py", 4568,
     '# prop named "error" must not suppress the onboarding observation.'),
    (_SUBSTRATE, '`:4676`', "tortoise/mcp_server.py", 4676,
     'D10 retires :Document —'),
)


def _resolve(pins, repo: Path = REPO) -> list[str]:
    """Every reason the *pins* do not hold at *repo*'s tree (empty list = they all hold)."""
    errors: list[str] = []
    for doc_rel, token, target_rel, line, fragment in pins:
        doc_text = (repo / doc_rel).read_text(encoding="utf-8")
        if token not in doc_text:
            errors.append(
                f"{doc_rel}: the citation `{token}` is gone — the row was re-pointed or dropped. "
                "Re-derive it against the head file rather than deleting the pin."
            )
            continue
        target_lines = (repo / target_rel).read_text(encoding="utf-8").splitlines()
        if not 0 < line <= len(target_lines):
            errors.append(
                f"{doc_rel}: `{target_rel}:{line}` is out of range "
                f"({len(target_lines)} lines) — the file shrank under the cite."
            )
            continue
        actual = target_lines[line - 1]
        if fragment not in actual:
            errors.append(
                f"{doc_rel} cites `{target_rel}:{line}` for {fragment!r}, but that line reads "
                f"{actual.strip()[:100]!r} — the cite rotted, or an offset was applied twice. "
                f"RE-DERIVE BY CONTENT: grep -n {fragment!r} {target_rel}"
            )
    return errors


def test_every_pinned_cite_lands_on_the_content_the_document_quotes() -> None:
    """The instrument: every row holds, on THIS tree."""
    errors = _resolve(_PINS)
    assert not errors, "\n".join(errors)


def test_the_resolver_reds_on_a_double_applied_offset() -> None:
    """Negative control — the exact defect: the loop's cite re-pointed at the `#7704` note below it.

    Reachable: it is the shipped pre-fix state of the m3 brief, reintroduced here by mutating a COPY of
    the shipped row with the cite token LEFT INTACT, so the failure is reported by the CONTENT arm and
    cannot be satisfied by the token arm (which is what a re-pointed token would trip first).

    The spurious line is DERIVED FROM CONTENT, not hardcoded: the note it must land on has moved twice
    since this control was written, and a hardcoded line number rotted into a line that no longer holds
    the note — the do-nothing control then failed for the wrong reason (the note check, not the
    content arm).
    """
    loop_line = 5254
    note_line = next(
        i + 1
        for i, line in enumerate((REPO / _SE).read_text(encoding="utf-8").splitlines())
        if "#7704 (MEASURED MECHANISM" in line
    )
    assert note_line > loop_line, "the `#7704` note must sit BELOW the loop it annotates"
    row = (_M3_BRIEF, "tortoise/search_engine.py:5254", _SE, loop_line,
           "for rank, (pid, _score) in enumerate(ranked)")
    doubled = (row[0], row[1], row[2], note_line, row[4])
    errors = _resolve((doubled,))
    assert errors, "a spurious +3 must red the resolver"
    assert f":{note_line}" in errors[0] and "#7704" in errors[0]
    assert "is gone" not in errors[0], "the content arm must be the one that fires"


def test_the_resolver_reds_when_the_document_no_longer_carries_the_cite() -> None:
    """Negative control for the other arm: a dropped/re-pointed cite cannot pass by being absent."""
    row = (_M3_BRIEF, "search_engine.py:99999", _SE, 5110,
           "for rank, (pid, _score) in enumerate(ranked)")
    errors = _resolve((row,))
    assert errors, "a cite the document does not carry must red the resolver"
    assert "is gone" in errors[0]


def test_the_pinned_documents_are_the_ones_this_diff_shifted() -> None:
    """The pin set is bounded to a named document list — it must not silently shrink.

    Reachable: a row deleted to make the suite pass is the failure mode; this count moves with a
    documented ADDITION only, never with a deletion.
    """
    docs = {row[0] for row in _PINS}
    # `_EV` joins at the de-conflict (`#14943`): the D-1 filter's THIRD address lives in
    # `tortoise/entity_verdict.py:46`, the bullet the `docs/00_index.md` row sends a reader to, so the
    # document set widens by that source file rather than by a new `docs/` path.
    # `_BLOCKERS` joins in the P12 review round 2: its `tortoise_ingest` record carried three
    # `file:line` cites with NO pin at all, and two were stale at the head that wrote them.
    assert docs == {_SUBSTRATE, _M3_BRIEF, _CENSUS, _EVIDENCE, _INDEX, _PLAN_4997, _EV,
                    _BLOCKERS}
    # 119 -> 21 at the test-bureaucracy cut: 101 of the 119 rows held at `origin/main`
    # `0fbfbb5b210c` pinned the deleted
    # `CAPABILITY-PLACEMENT-AUDIT.md` (counted BY DOCUMENT, which is why the number is larger than
    # the 88 that name the `_AUDIT` constant — thirteen rows spell that path literally), and the
    # audit-derived census/enumeration rows around them went with the apparatus that graded that
    # document's prose. Of the 18 rows that survive the cut, all 18 are for the six documents that set
    # held at that base (`_EV` joins only at `#14943`, below) and are otherwise UNCHANGED: three of them
    # were briefly dropped by this cut because a re-cut keyed on the constants misses a row that spells
    # its path literally, which is the anti-shrink
    # arm doing its job (#14428 review round 1, P1). The arithmetic, measured by AST against
    # `origin/main:tests/test_12184_shifted_cites.py` rather than counted by hand: the base holds 18
    # surviving rows and this head holds 21. The three that are not survivors are `_CENSUS`'s two
    # probe re-points (the cut's own docstring rewrite moved them one line, and this file's rule is
    # that every re-point carries a content pin) plus `_INDEX`'s `sdk.py:22127`, which the base
    # WRITES but does not PIN — its row was lost as a casualty of `#14038`'s merge resolution, and an
    # address a surviving document writes with no row is the uncovered-claim class this file refuses.
    # Two of the eighteen are re-worded at the rebase (`(opening `:37815`` -> `opening `:37815``, and
    # likewise `:37855`) with STRICTER fragments, so their coverage grew and none was dropped.
    # Add a row when a real correction touches an unpinned site, and update this count in the same commit.
    # 21 -> 26 on #14671: five corrections landed on cites that had NO row at all — §5's
    # `tortoise/live.py:1371,1381` (the #11928 move), §5's second `:Document` number in the same
    # sentence pair (`:38024` -> `:38025`), and the pair of negative-claim addresses in the same
    # parenthesis (`:37126` -> `:37483`, `:37366` -> `:37514`). All four were green-by-absence; a
    # re-point that touched them could not red anything, which is the uncovered-claim class this file refuses.
    # 26 -> 28 on #14737 (final review, P3): the `_M3_BRIEF` §6.2 pair cited `SEARCH-ARCHITECTURE.md`
    # `:247`/`:268` for sentences that live at `:315`/`:336` — no row existed for either, so the
    # mis-cite shipped green inside a merge commit claiming every cite re-verified.
    # 28 -> 30 at the `#14943` de-conflict: `tortoise/entity_verdict.py` carries exactly TWO `sdk.py`
    # cites and BOTH were stale on `main` — the D-1 filter (`:46`) and the merge verb's survivor
    # rejection (`:109`) — with no row for either, so re-pointing them alone would have shipped green.
    # 33 -> 35 at the `origin/main` 0802c983 merge: the `+4`/`+3`/`+32` re-derivation swept the
    # figures a reader can grep but no row graded, and TWO of them were wrong in that same
    # paragraph — `:Document` after the `:Source` line, and the `mcp_server.py` retirement
    # prose (a file the base never touched). Each now has a row, so the next merge reds instead
    # of shipping a figure that its own neighbours refute.
    # ⛔ 39 -> 37 -> 39: the `origin/main` `8b19a388` merge DROPPED TWO OF `main`'s PINS — the
    # `:149` `_STATUS_FILTERED_LABELS` declaration and the `:3193-3202` Cypher range — while a
    # comment here claimed the set of (source, content) pairs was unchanged. MEASURED: both figures
    # resolve at this tree (`grep -n '_STATUS_FILTERED_LABELS: tuple' tortoise/search_engine.py` ->
    # `149:`; `sed -n '3193p' tortoise/search_engine.py` -> the `CALL db.idx.fulltext.queryNodes(`
    # line), and neither row was a duplicate of a pair that survived, so both were restored and the
    # count is `main`'s again. What MAY be dropped is a second row for a pair that is already graded;
    # what may not is a row only `main` carried.
    assert len(_PINS) == 41, (
        f"_PINS carries {len(_PINS)} rows, not 41 — a re-pointed cite was added or dropped without "
        "this count. Every re-point a branch writes must carry a content pin."
    )


#: ⛔ RESTORED (#13494, fresh-context review at `1038810281`), and kept through the 2026-11-23
#: cut. This arm exists on `origin/main` and was DROPPED once before by the `#13345` integration
#: merge (`66e5fe9293`) without a word in any commit message; every later forward merge re-dropped
#: it because the branch tip already lacked it. Deleting it bought nothing and cost the only arm
#: that DERIVES an address instead of comparing two hardcoded literals. `_PINS` cannot replace it:
#: a coordinate edit of the doc token, the pin line and the pin fragment satisfies every pin while
#: two documents still name two different lines. It reads ONLY documents that survive the cut, so
#: no part of row B2 reaches it — which is why it is here and not in the retired apparatus.

def test_the_dedup_filter_is_one_address_in_both_documents_that_promise_it() -> None:
    """The CROSS-DOCUMENT arm — `_PINS` cannot see it.

    `docs/00_index.md`'s D-1 row states the promise in as many words: *"the filter it names is at
    `sdk.py:<n>` at this head, and `ENTITY-VERDICT-BANDS.md` carries the same number"*. Every row in
    `_PINS` is satisfied by its OWN document, so two documents naming two DIFFERENT lines both pass every
    pin — which is the shipped `#13345` state, measured: `docs/00_index.md` `sdk.py:27943` (prose at the
    head, and the filter at no head) against `ENTITY-VERDICT-BANDS.md` `sdk.py:27938` (the value before
    `#13290` moved it). The row that claims agreement was the only thing that had to hold, and nothing
    checked it: the `+5` delta was applied to one document and not the other, and the promise broke
    while reading as a correction.

    NON-VACUOUS on that tree: the two addresses differ (`27866` vs `27861`), so the first assertion reds;
    and neither opens on `dedup_reviewed IS NULL`, so the second reds independently. The address is
    read out of each document by regex rather than hardcoded, so this arm survives a legitimate future
    re-derivation of BOTH rows together (which is the only edit that keeps the promise true).
    """
    def address_beside(doc_rel: str) -> str:
        lines = (REPO / doc_rel).read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if "dedup_reviewed" not in line:
                continue
            # `ENTITY-VERDICT-BANDS.md` puts the address on the line AFTER the marker; `00_index.md`
            # carries both on one line. One line of slack covers both, and the regex is anchored on
            # the qualified `sdk.py:` form so a bare `:NNNN` elsewhere on the line cannot be picked up.
            window = " ".join(lines[i:i + 2])
            found = re.search(r"sdk\.py:(\d{4,5})", window)
            if found:
                return found.group(1)
        raise AssertionError(
            f"{doc_rel} carries no `sdk.py:NNNN` address beside its `dedup_reviewed` marker — the D-1 "
            "filter cite was dropped rather than re-derived."
        )

    index_addr = address_beside(_INDEX)
    bands_addr = address_beside(_EVIDENCE)
    assert index_addr == bands_addr, (
        f"the two documents disagree on the D-1 dedup filter: `docs/00_index.md` says `sdk.py:{index_addr}` "
        f"and `ENTITY-VERDICT-BANDS.md` says `sdk.py:{bands_addr}`, while `docs/00_index.md` promises the "
        "latter \"carries the same number\". Only one address can open at any head, so one of the two "
        "readers is sent to the wrong line. Re-derive BOTH from the statement "
        "(`grep -n 'dedup_reviewed IS NULL' tortoise/sdk.py`) rather than re-pointing one by a delta."
    )
    target = (REPO / _SDK).read_text(encoding="utf-8").splitlines()
    assert 0 < int(bands_addr) <= len(target), (
        f"`sdk.py:{bands_addr}` is out of range ({len(target)} lines) — the file shrank under the cite."
    )
    assert "dedup_reviewed IS NULL" in target[int(bands_addr) - 1], (
        f"both documents agree on `sdk.py:{bands_addr}`, but that line is "
        f"{target[int(bands_addr) - 1].strip()[:100]!r} — agreeing on the wrong line is still wrong, and "
        "it is the reason this arm checks content as well as agreement."
    )


#: Every address a TOKEN names, as `(first, last)` spans. One span per match, never the hull of
#: a token's numbers — see `_token_spans`.
#: ⛔ The first group is a COMMA LIST (`:1371,1381`, `:36687,36718` — the shape these documents
#: actually write for a two-line cite), not a single number. Reading only the number after the
#: colon made a comma token name ONE address, so its second line could be re-pointed while the row
#: stayed green — the false PASS the `/`-form control below refuses, one spelling further out.
_TOKEN_SPAN = re.compile(r":(\d+(?:,\d+)*)(?:-(\d+))?")


def _token_spans(token: str) -> list[tuple[int, int]]:
    """EVERY address the *token* names, as `(first, last)` spans — empty when it names none.

    One span per address match, never the hull of a token's numbers: a token naming two
    unrelated addresses (`:58603`/`:58605`) names two lines, NOT the line between them. Taking
    `min..max` over every number turned such a token into a range, so the arm accepted the `58604`
    the token never mentions — the exact false PASS this arm exists to refuse, one indirection
    further out.

    A COMMA list is two addresses for that same reason (`:1371,1381`), and each member gets its own
    span; a `-END` suffix ranges only the LAST member (`:1371,1381-1390` = one line + one range).
    Reading just the first member was a live hole, not a hypothetical: `#14671`'s fix first had to
    write the two `live.py` cites as SEPARATE mentions of the arm — a workaround, now unnecessary
    and no longer needed by any row, because the arm reads the form the documents write.

    ⛔ RESTORED (round 4, P1) after the test-bureaucracy cut dropped it with the deleted
    document's apparatus. It grades `_PINS`, which SURVIVES: the subject is the pin table, not
    the census. Only its `_MAIN_SET_MISSED` leg is gone, because that table died with the
    document it described.
    """
    spans: list[tuple[int, int]] = []
    for match in _TOKEN_SPAN.finditer(token):
        members = [int(n) for n in match.group(1).split(",")]
        spans.extend((n, n) for n in members[:-1])
        spans.append((members[-1], int(match.group(2) or members[-1])))
    return spans


def _rows_outside_their_token(rows) -> list[str]:
    """Rows whose graded line is NOT inside the address the row's OWN token names.

    *rows* is `_PINS`' 5-tuples; only the token, the target and the graded line are read.
    """
    problems: list[str] = []
    for row in rows:
        token, target_rel, line = row[1], row[2], row[3]
        spans = _token_spans(token)
        if not spans:
            # A row whose token names NO address cannot be checked by this arm, so passing it
            # silently would be the arm vouching for a claim it never read (fail-open).
            problems.append(
                f"{target_rel}: the row pins `{token}`, which names NO line address, so this "
                f"arm cannot check the line it GRADES ({line}) — an unverifiable row passes by "
                "being unreadable, which is a fail-open in a gate. Give the token the address "
                "the fragment sits on."
            )
            continue
        if any(first <= line <= last for first, last in spans):
            continue
        named = " / ".join(
            f"{first}" if first == last else f"{first}..{last}" for first, last in spans
        )
        problems.append(
            f"{target_rel}: the row pins `{token}`, which names {named}, but it "
            f"GRADES line {line} — a graded line outside its own token is a DEFENDER: the "
            "content arm opens the line the fragment lives on while the token arm only asks "
            "whether the string occurs anywhere in the document, so a document that names a "
            "stale address for that line stays green. Re-point the DOCUMENT to the address the "
            "fragment actually sits on, then re-point this row to the same number."
        )
    return problems


def test_every_pinned_row_grades_a_line_inside_the_address_its_token_names() -> None:
    """The token IS the claim: a row that grades some other line defends a stale cite.

    MEASURED, and shipped in the reviewed tree: two rows pinned a STALE address while grading the
    CORRECT line — `(":31496", sdk.py, 31551)` for the §2.5 `:Tag` header entry and
    `(":37534` in `_file_human_approval`", sdk.py, 37547)` in the substrate map. Both arms were
    green: `_resolve`'s content arm opened `31551` / `37547` (where the fragment is), and its token
    arm only asks whether the token string occurs SOMEWHERE in the document (it did). So the
    document could name an address 55 lines above the statement it describes — the `#13290` class this
    file exists to stop — with nothing red.

    A RANGE is anchored on the line inside it that carries the fragment (the file's stated
    convention), so the arm accepts any line in `START..END`; a single-value token must grade that
    value exactly, and a token naming SEVERAL addresses accepts only a line one of them names —
    never the hull between them, and never nothing at all (the two fail-open doors the controls
    below re-open).

    Non-vacuity is the negative controls below, which re-introduce the shipped shapes.
    """
    problems = _rows_outside_their_token(_PINS)
    assert not problems, "\n".join(problems)


def test_every_pinned_token_occurs_exactly_once_in_its_document() -> None:
    """One pin, one SITE — a token occurring twice can have one site re-pointed with nothing red.

    This is the surviving half of `_TOKEN_OCCURRENCES` (round 4, P1). That table carried per-token
    counts AND a `declared == pinned` set equality; the set equality is subsumed by `_PINS`, but the
    COUNT was not, and the anti-shrink arm cannot express it: a row deleted and another added inside
    the same document set satisfies both the document-set equality and the row count the anti-shrink
    arm asserts. Measured at this head: every token occurs exactly once, so the invariant is green and
    load-bearing rather than aspirational.

    ⛔ DERIVED, not transcribed: no count is written down here, because a transcribed count is the
    figure-rot class this file exists to catch (a table of per-token literals would be stale the moment a
    document legitimately mentions a site twice). The remedy for a genuine second mention is the
    file's own convention — carry enough TABLE context in the token to make it unique, and pin the
    second site as its own row.
    """
    repeated = []
    for doc_rel, token, _target, _line, _frag in _PINS:
        count = (REPO / doc_rel).read_text(encoding="utf-8").count(token)
        if count != 1:
            repeated.append(
                f"{doc_rel}: `{token}` occurs {count}x, not 1x — one site can now be re-pointed "
                "alone while this pin stays green. Make the token specific enough to name one site "
                "(add its table/sentence context), or pin each site as its own row."
            )
    assert not repeated, "\n".join(repeated)


def test_the_token_span_arm_reds_on_a_row_that_grades_another_line() -> None:
    """Negative control — the SHIPPED pre-fix shape: stale token, correct line, green.

    The synthetic rows name `_SUBSTRATE` rather than `_AUDIT` (the deleted document) because
    `_rows_outside_their_token` reads only the token, target and line; the doc field is carried for
    the error message. The `:37534` row below is the REAL shipped one, from the surviving
    `SUBSTRATE-REBUILD-MAP.md`; the document has since re-pointed that address — `:37877` at
    `#14381`, `:37930` at `#14428`, `:38785` at this head — which
    is why the control's token is synthetic and reads no document.
    """
    stale = (_SUBSTRATE, "`:31496`", _SDK, 31551, "MATCH (p:Point)-[:TAGGED]->(t:Tag {name:$tag})")
    problems = _rows_outside_their_token((stale,))
    assert problems, "a token naming `:31496` must not be allowed to grade line 31551"
    assert "31496" in problems[0] and "31551" in problems[0], problems[0]
    # The substrate-map row the same review found, in its shipped form.
    shipped = (_SUBSTRATE, "`:37534` in `_file_human_approval`", _SDK, 37547, "``:Document`` node).")
    assert _rows_outside_their_token((shipped,)), "the `:37534` row graded 37547 must red"
    # A range token is accepted on any line INSIDE the range it names (the anchor convention).
    inside = (_SUBSTRATE, "`:7599-7602`", _SE, 7602, "MATCH path = (seed)-[:IMPL|NAND*1..{max_hops}]-(n:Point)")
    assert not _rows_outside_their_token((inside,)), "a line inside the named range must pass"


def test_a_token_naming_two_addresses_does_not_vouch_for_the_hull_between_them() -> None:
    """Negative control — the fail-open `min..max` left in this arm, re-opened here.

    On the PRE-FIX code `_token_span` returned `(min(numbers), max(numbers))` over EVERY number a
    token carries, so a token naming two unrelated addresses became a range spanning the gap: the
    arm accepted the `58604` neither address names. That is the same false PASS this arm exists to
    refuse — a row asserting an address the document does not carry — so it is refused here rather
    than recorded as a residual.
    """
    between = (_SUBSTRATE, "`:58603`/`:58605`", _SDK, 58604, "rows = proj.g.query(")
    assert _rows_outside_their_token((between,)), (
        "a token naming :58603 and :58605 must NOT vouch for the line between them"
    )
    # …and each address it DOES name is still accepted, so the tightening rejects only the hull.
    for named in (58603, 58605):
        row = (between[0], between[1], between[2], named, between[4])
        assert not _rows_outside_their_token((row,)), (
            f"{named} is an address the token names, so it must pass"
        )
    # ⛔ The COMMA spelling — the shape these documents actually write (`:1371,1381`,
    # `:36687,36718`) — was the SAME false PASS until `#14671`: `:(\d+)` read only the FIRST number,
    # so a comma token named one address and its second line could be re-pointed with no row grading
    # it. That is why this PR's own fix first had to split its two cites in PROSE; the arm now reads
    # the form, so the split is a readability choice rather than a requirement.
    # MEASURED non-vacuous: the `comma` row below IS a problem on the pre-fix regex ("names 1371, but
    # it GRADES line 1381") and is silent on this one; the hull between the members is still refused.
    comma = (_SUBSTRATE, "`:1371,1381`", "tortoise/live.py", 1381,
             ":data:`KIND_PROPERTIES` for the scope")
    assert not _rows_outside_their_token((comma,)), (
        "a comma token names BOTH addresses, so grading the second must pass"
    )
    hull = (comma[0], comma[1], comma[2], 1376, comma[4])
    assert _rows_outside_their_token((hull,)), "the comma form must still refuse the hull"


def test_a_row_whose_token_names_no_address_is_reported_not_skipped() -> None:
    """Negative control — an unreadable row must not pass by being unreadable.

    On the PRE-FIX code `_token_span` returned `None` for a token with no digits and the loop
    `continue`d, so such a row was silently exempt from the arm — the gate vouching for a claim it
    never read.

    ⛔ NO ROW COUNT HERE ON PURPOSE: an earlier form said "0 of 112", then a peer lane added three
    `_PINS` rows and the sentence was silently two rows stale — the same unverified-literal class this
    file exists to catch, in prose. The arm scans whatever `_PINS` holds.
    """
    unaddressed = (_SUBSTRATE, "`_file_human_approval`", _SDK, 37547, "``:Document`` node).")
    assert _rows_outside_their_token((unaddressed,)), (
        "a row whose token names no address must be REPORTED, not skipped"
    )


def test_the_resolve_content_arm_is_unchanged_by_the_token_arm() -> None:
    """The two arms are independent: a row can be content-correct AND token-stale.

    `_resolve` answers two questions — does the token still occur, and does the GRADED line carry
    the fragment — and a row that pins one address while grading another satisfies BOTH (the token
    exists, and the graded line does carry the fragment). That is what the shipped rows
    demonstrated, and why a separate arm was needed instead of a stricter `_resolve`.

    Built from REAL surviving artifacts rather than a synthetic token: `SUBSTRATE-REBUILD-MAP.md`
    carries both `:3542` and `search_engine.py:3544`, and line 3544 is the line that carries the
    fragment, so this row is exactly the shape — content arm silent, token arm red.
    """
    correct_line_wrong_token = (
        _SUBSTRATE, "`:3542`", _SE, 3544, "``:Source``/``:Document`` row must not contribute",
    )
    assert _resolve((correct_line_wrong_token,)) == [], (
        "the content arm must stay silent here — that silence is why the token arm exists"
    )
    assert _rows_outside_their_token((correct_line_wrong_token,)), (
        "the token arm must red on the same row the content arm passes"
    )


# ⛔ CUT (B4 test-bureaucracy cut, 2026-11-23): `test_the_epic_bundles_i7_prose_cites_the_range_
# its_row_carries` lived here. It compared a `:START-END` label printed in
# `tests/test_7949_capstone_measure.py` against `04-plan.md`'s I7 row — progress-DOC prose, and
# both of its inputs are deleted by this batch (the label went with the org_info span pin). The
# arm cannot run without them, and the alternative — planting the label in a surviving comment —
# would leave it grading prose that nothing else verifies.



# ══════════════════════════════════════════════════════════════════════════════════════════════
# `#15229` — the write-verb audit enumeration in `tortoise/entity_reads.py`.
#
# The module's `ro_query` paragraph enumerates, ROUTE BY ROUTE, the resolutions that can mint a
# graph through a write-verb wrapper, and its own text states the stakes: a reader auditing those
# routes takes the paragraph as the COMPLETE residual, so an address that lands somewhere else is a
# false clean verdict on a route.
#
# Every locus is named `file:line`. At birth (`06886cb639`, #14592) all thirteen were right; at
# `origin/main` `f4e40147fc` all thirteen were WRONG — +16, +35, +92, +276, +408, +438, +452, +530,
# EIGHT distinct deltas across four files, because inserts landed at several points (the largest
# group sharing a delta is four, so a single-N shortcut is wrong for at least nine of the thirteen).
# A reader following `sdk.py:38239` for `_raw_entry_for_point`'s minting read landed 438 lines away.
#
# ⛔ AND IT ROTTED A SECOND TIME BEFORE THIS ARM LANDED, which is why the repair is graded rather
# than re-anchored and forgotten: between `f4e40147fc` and `origin/main` `c5679bfdd7` — eleven
# commits, none touching this comment — `tortoise/sdk.py` changed 42 lines (41 added, 1 removed;
# net `+40`, 64868 → 64908) under `#15214`'s one-connection-per-process rewrite and
# `#15108`/`#15119`'s door changes, and `tortoise/projection/__init__.py` changed 318 (310 added,
# 8 removed; net `+302`, 24149 → 24451). ⛔ The 42 and 318 are `--stat`'s CHANGED-line totals, not
# net gains — read as net they would contradict the deltas that follow, and the net is not even the
# cite's delta (the one `projection/__init__.py` cite moved `+293`, not `+302`). Re-measured BY
# CONTENT at `c5679bfdd7`, all nine `sdk.py` cites had moved `+40` and the `projection/__init__.py`
# cite `+293`, while `navigation.py:111` and `ep.py:825`/`:839` were still right. A lane that
# repaired the numbers at `f4e40147fc` and stopped would have shipped thirteen cites correct for
# exactly as long as it took `main` to take one more insert.
#
# ⛔ WHY THESE ARMS GRADE STRUCTURE AND NOT THE NUMBER — the same call this file's header records
# for the document loop it cut. A `(file, line, verbatim fragment)` table over
# `sdk.py`/`ep.py`/`navigation.py`/`projection/__init__.py` would pin a number that every insert
# above it moves, so it would red a lane that never touched this comment. (The ~45 runner-hours/day
# this file's header records belongs to THAT loop — a 208-cite document table — and is NOT a
# measurement of this thirteen-row one; the cost argument here is structural, not a figure.)
# So the rows assert what the prose actually
# claims — THE ADDRESS FALLS INSIDE THE LOCUS THE COMMENT NAMES — resolved from the file's AST.
# That catches 12 of the 13 shipped rot instances (an address that has drifted out of its function,
# or before its `def`) and stays green through inserts that stay INSIDE the named function, which is
# what almost every edit does. ⛔ The thirteenth is `navigation.py:95`, whose stale number had drifted
# into `_resolve_root`'s DOCSTRING — still inside the span, so this arm cannot see it. That case is
# why re-anchoring stays BY CONTENT: no structural arm distinguishes a cite that landed on the right
# function's prose from one that landed on its statement.
#
# Four arms, and each fails where the others are silent:
#   * an address that has left the function the comment names,
#   * a repair that moved the comment's addresses but not this table (or the reverse), which would
#     leave two copies grading different rulers with both reading green,
#   * the PROSE's binding of a locus NAME to a number — swapping two labels between bullets is a
#     permutation of an unchanged set, so the two arms above are both silent on it, and
#   * the ORDER of the sub-cites inside one locus, which is how a role swap (`the Subject arm at
#     X and the delegation rels at Y` with X and Y exchanged) is caught without pinning a number.
#
# ⛔ NONE OF THEM GRADES A LINE NUMBER AS THE THING IT ASSERTS — what they grade is the LOCUS an
# address falls in, the file+line PAIR, a phrase->address binding, and relative order. So an insert
# INSIDE a named locus leaves every arm green, and an insert ABOVE a row's `def` moves that address
# out of its locus and reds arm 1 — intended, because the address is now wrong. ⛔ An earlier cut
# called them unconditionally "insert-invariant", which was false: the table itself asserts thirteen
# line numbers, and one line inserted at `sdk.py:1` reds `31190` and `39042` today.
#
# ⛔ The table is NOT a second source of truth for the numbers: it MIRRORS the comment, and the
# second arm is what keeps it mirrored. Re-anchoring is always BY CONTENT — grep the statement the
# comment names and re-anchor on the line that carries it.

_ENTITY_READS = "tortoise/entity_reads.py"

#: `(module path, cited line, the EXACT dotted locus the comment names for it)`.
#: ⛔ `locus` is the innermost scope, not the outermost: only the cache-arm row lands in a nested
#: helper (`TortoiseSDK._get_point._cache_answer`), and it is graded against THAT locus rather than
#: its parent, so the row cannot be satisfied by pointing anywhere else in `_get_point`. An earlier
#: cut accepted `found.startswith(f"{locus}.")`, which made the nested distinction unenforceable
#: (a coordinated re-anchor of comment AND table to any line inside the parent stayed green).
#: ⛔ HONEST RESIDUAL, so the guarantee is not overclaimed: these four arms grade each bullet's
#: locus NAME against its address (arm 4), the phrase -> address binding for the two sub-loci whose
#: roles are easy to exchange (arm 3), and each address's LOCUS (arm 1). They do NOT grade every
#: sub-locus DESCRIPTION: the cache-arm phrase and any other in-prose sub-locus wording is
#: unconstrained, so a permutation that preserves each bullet's leading name, the two declared
#: phrases and relative order stays green. An edit that moves an address AND rewrites its row's
#: `locus` shallower is a change of the graded claim, not a mis-cite — no self-consistent table can
#: catch that, which is why the locus strings are spelled exactly and a reviewer of such a diff is
#: the remaining control. ⛔ AND THE PRACTICAL CONSEQUENCE, which is the dominant one: an insert
#: INSIDE a named locus moves the cite off its statement while every arm stays green — the address is
#: still in the right function, so no structural arm can object. That is the rot this family actually
#: suffers (the shipped instances drifted 438 and 530 lines, inside the same file), and it is caught
#: only by re-deriving BY CONTENT when a citation is relied on, not by this table.
_ENTITY_READS_ROUTE_CITES: tuple[tuple[str, int, str], ...] = (
    ("tortoise/projection/__init__.py", 21546, "FalkorProjection._resolve_entity"),
    ("tortoise/navigation.py", 111, "_resolve_root"),
    ("tortoise/ep.py", 825, "TortoiseEP._read_node"),
    ("tortoise/ep.py", 839, "TortoiseEP._read_node"),
    ("tortoise/sdk.py", 32369, "TortoiseSDK._list_sources"),
    ("tortoise/sdk.py", 31190, "TortoiseSDK._get_point"),
    ("tortoise/sdk.py", 31275, "TortoiseSDK._get_point._cache_answer"),
    ("tortoise/sdk.py", 39025, "TortoiseSDK._raw_entry_for_point"),
    ("tortoise/sdk.py", 39042, "TortoiseSDK._provenance"),
    ("tortoise/sdk.py", 39074, "TortoiseSDK._provenance"),
    ("tortoise/sdk.py", 39078, "TortoiseSDK._provenance"),
    ("tortoise/sdk.py", 39115, "TortoiseSDK._provenance"),
    ("tortoise/sdk.py", 44574, "TortoiseSDK._uncalibrated_ep_participants"),
)

#: The enumeration's own boundaries in the comment. The last two arms read only this slice, so the
#: `file:line` cites elsewhere in the module (which name other subjects) are not dragged in.
_ENTITY_READS_BLOCK_START = "Enumerated PER ROUTE rather than counted"
_ENTITY_READS_BLOCK_END = "The unit is ENTRY-POINT HELPERS"

#: `#15229` arm 3: the sub-cites inside ONE locus, grouped by module, listed ASCENDING. ⛔ The
#: order of each tuple is NOT what the arm grades — `wanted = set(lines)` discards it, so this
#: declaration carries MEMBERSHIP only (`sdk.py`'s `_provenance` rows, `ep.py`'s `_read_node`
#: rows). The ``actual != sorted(actual)`` clause grades the TABLE's own order, which is where an
#: out-of-order edit is caught; a role swap between the two phrases `_ENTITY_READS_SUB_LOCI`
#: declares is caught by that map below (any OTHER in-prose sub-cite swap is ungraded — see the
#: residual above), not by this tuple.
_ENTITY_READS_ORDERED: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("tortoise/sdk.py", (39042, 39074, 39078, 39115)),  # `_provenance`: def < same-entity < Subject < delegation
    ("tortoise/ep.py", (825, 839)),  # `_read_node`: def < its `self.g.query`
)

#: `#15229` arm 3: the PROSE's own phrase -> address binding, which is what a role swap breaks. No
#: line number appears here except the address each phrase must name, so it is insert-invariant.
_ENTITY_READS_SUB_LOCI: tuple[tuple[str, int], ...] = (
    ("Subject arm", 39078),
    ("delegation rels", 39115),
)


def _entity_reads_module_for(cited: str, modules: set[str]) -> list[str]:
    """Table modules a comment cite can mean: the exact path, or the one it suffixes (`sdk.py`)."""
    return [m for m in modules if m == cited or m.endswith(f"/{cited}")]


def _entity_reads_module_stem(module: str) -> str:
    """The dotted-name prefix a comment bullet may put in front of a locus: the file's module stem.

    `tortoise/sdk.py` -> `sdk`; `tortoise/projection/__init__.py` -> `projection`. Used to admit
    `ep.TortoiseEP._read_node` while refusing `TortoiseSDK._resolve_root`.
    """
    parts = module.removesuffix(".py").split("/")
    return parts[-2] if parts[-1] == "__init__" else parts[-1]


def _entity_reads_scopes(path: Path) -> list[tuple[int, int, str]]:
    """`(first line, last line, dotted name)` for every function/method, nesting included.

    The dotted name carries the enclosing scopes (`TortoiseSDK._get_point._cache_answer`), because
    ONE row's locus is a nested helper — the cache arm IS the locus, and grading it against its
    parent method alone would not distinguish it from that method's other reads. (Measured by
    resolving all thirteen rows: `sdk.py:31275` is the only row whose table locus is a nested
    helper; the other twelve resolve to a scope that IS their locus.)

    Classes are recorded too, so a line in a class BODY but outside every method reports the class
    rather than `None` — otherwise the failure message a fixer reads would say "module level" about
    a line inside `class TortoiseSDK`.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, int, str]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                name = f"{prefix}{child.name}"
                found.append((child.lineno, getattr(child, "end_lineno", None) or child.lineno, name))
                walk(child, f"{name}.")
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{child.name}"
                found.append((child.lineno, getattr(child, "end_lineno", None) or child.lineno, name))
                walk(child, f"{name}.")
                continue
            walk(child, prefix)

    walk(tree, "")
    return found


def _entity_reads_locus(scopes: list[tuple[int, int, str]], line: int) -> str | None:
    """The deepest named scope whose span contains `line`, or None if it is module-level."""
    hits = [s for s in scopes if s[0] <= line <= s[1]]
    if not hits:
        return None
    return max(hits, key=lambda s: (len(s[2]), -s[0]))[2]


def test_the_entity_reads_route_cites_fall_inside_the_locus_the_comment_names() -> None:
    """`#15229` arm 1: an address that has drifted out of the named function is a lie."""
    by_file: dict[str, list[tuple[int, int, str]]] = {}
    wrong: list[str] = []

    for module, line, locus in _ENTITY_READS_ROUTE_CITES:
        if module not in by_file:
            by_file[module] = _entity_reads_scopes(REPO / module)
        found = _entity_reads_locus(by_file[module], line)
        # EXACT innermost locus: the cache-arm row names `_get_point._cache_answer` and must not be
        # satisfied by any other line in `_get_point`.
        if found != locus:
            wrong.append(f"{module}:{line} should be inside `{locus}` but resolves to `{found}`")

    assert not wrong, (
        "`entity_reads.py`'s write-verb enumeration names loci that are not there:\n" + "\n".join(wrong)
    )


def test_the_entity_reads_comment_and_its_table_name_the_same_addresses() -> None:
    """`#15229` arm 2: a repair that moves one copy and not the other leaves two rulers.

    Grades `(FILE, line)` PAIRS, not bare numbers. ⛔ An earlier cut reduced each cite to its line
    number and compared sets of ints, which left the file component ungraded: re-pointing
    `projection/__init__.py:21546` to `navigation.py:21546` (a file with 811 lines, so the address
    cannot resolve at all) stayed 13-of-13 green.

    A bare `:NNN` continuation cite inherits the last `*.py` named before it, because that is what
    the comment's own prose does (`ep.py:825`, then "the `self.g.query` at `:839`").
    """
    source = (REPO / _ENTITY_READS).read_text(encoding="utf-8")
    start = source.index(_ENTITY_READS_BLOCK_START)
    block = source[start : source.index(_ENTITY_READS_BLOCK_END, start)]

    named_in_comment: set[tuple[str, int]] = set()
    current_file: str | None = None
    #: The comment cites BASENAMES (`sdk.py:44463`) while the table carries repo-relative paths
    #: (`tortoise/sdk.py`), so each cited name is resolved to the ONE table module it suffixes —
    #: and a name matching no module, or more than one, is itself a finding. That keeps the FILE
    #: component graded (the hole an int-only set left open) without letting an ambiguous
    #: `__init__.py` silently resolve to whichever module the table happened to list first.
    table_modules = {module for module, _, _ in _ENTITY_READS_ROUTE_CITES}
    ambiguous: list[str] = []

    def _resolve(cited: str) -> str:
        hits = _entity_reads_module_for(cited, table_modules)
        if len(hits) != 1:
            ambiguous.append(f"`{cited}` matches {sorted(hits) or 'no table module'}")
            return cited
        return hits[0]

    for file_part, line_part, bare_line in re.findall(
        r"([A-Za-z_][A-Za-z_/.\-]*\.py):(\d{2,})|:([0-9]{2,})(?![\d])", block
    ):
        if file_part:
            current_file = _resolve(file_part)
            named_in_comment.add((current_file, int(line_part)))
        elif current_file is not None:
            named_in_comment.add((current_file, int(bare_line)))
        else:
            # ⛔ FAIL CLOSED. An earlier cut dropped a bare `:NNN` that appeared before the slice's
            # first `*.py`, so a cite the table does not grade vanished instead of failing.
            ambiguous.append(f"bare `:{bare_line}` appears before any `*.py` the table can resolve")

    assert not ambiguous, (
        "the comment cites a file this table cannot resolve to exactly one module: "
        + "; ".join(ambiguous)
    )

    in_table = {(module, line) for module, line, _ in _ENTITY_READS_ROUTE_CITES}

    assert in_table <= named_in_comment, (
        "these (file, line) pairs are graded by this table but no longer appear in the comment "
        f"(a re-anchoring moved the comment and not the table): {sorted(in_table - named_in_comment)}"
    )
    assert named_in_comment <= in_table, (
        "the comment carries `file:line` cites this table does not grade, so a rotted one would "
        f"still read green: {sorted(named_in_comment - in_table)}"
    )


def test_the_entity_reads_prose_binds_each_sub_locus_to_its_own_address() -> None:
    """`#15229` arm 3: a role swap INSIDE one locus permutes the set, and arms 1-2 are both silent.

    `the Subject arm at :39078 and the delegation rels at :39115` swapped is still thirteen
    addresses, still all inside `_provenance`, still the same set of `(file, line)` pairs — so arms 1
    and 2 stay green while the comment now describes the wrong statement for each number. A
    per-bullet ASCENDING check does not work here (`_provenance`'s bullet legitimately cites
    39042, 39078, 39115, 39025, 39074 — not ascending), so the phrase->address binding is declared
    and graded on the NORMALISED prose, which contains no line number but the ones cited.

    ⛔ An earlier cut of this arm asserted only the TABLE's ordering, and stayed green on the swapped
    COMMENT — it graded a copy the defect does not live in. That is the failure this arm exists for,
    committed by this arm; it is why the phrase table is declared rather than inferred.
    """
    flat = re.sub(r"\s*#\s*", " ", (REPO / _ENTITY_READS).read_text(encoding="utf-8"))
    flat = re.sub(r"\s+", " ", flat)

    wrong: list[str] = []
    for phrase, line in _ENTITY_READS_SUB_LOCI:
        found = re.search(rf"the {re.escape(phrase)} at `:(\d+)`", flat)
        if found is None:
            wrong.append(f"the prose no longer says \"the {phrase} at `:NNN`\"")
        elif int(found.group(1)) != line:
            wrong.append(f"the prose says the {phrase} is `:{found.group(1)}`, expected `:{line}`")

    # The ARTIFACT's own order — read from `_ENTITY_READS_ROUTE_CITES`, in table order — so a swap
    # made in the table is caught. ⛔ An earlier cut compared `_ENTITY_READS_ORDERED` to its own
    # `sorted()`, which no edit to any artifact can falsify: an inert assertion dressing as a check.
    # ⛔ `graded` (the set of EVERY table line) used to gate the comprehension below, which made
    # that clause true for every row it iterated — an inert filter reading as if it enforced
    # something module-scoped. The module scoping is the `m == module` clause in the `actual`
    # comprehension below (unexercised today: no line number appears under two modules, so
    # deleting it produces the same `actual` for both groups); `line in wanted` only restricts to
    # this ORDERED group's own lines, and de-duplicates nothing — a line twice in the table stays
    # twice in `actual`.
    table_rows = {(module, line) for module, line, _ in _ENTITY_READS_ROUTE_CITES}
    for module, lines in _ENTITY_READS_ORDERED:
        wanted = set(lines)
        actual = [line for m, line, _ in _ENTITY_READS_ROUTE_CITES if m == module and line in wanted]
        if actual != sorted(actual):
            wrong.append(f"{module}: the table lists these sub-cites out of order: {actual}")
        for line in lines:
            if (module, line) not in table_rows:
                wrong.append(f"{module}:{line} is asserted here but is not a graded table row")

    assert not wrong, "the prose binds a sub-locus to the wrong address:\n" + "\n".join(wrong)


def test_the_entity_reads_prose_binds_each_locus_name_to_its_own_address() -> None:
    """`#15229` arm 4: the arms above grade WHICH addresses exist; none graded WHICH NAME they carry.

    Swapping two bullet labels (`navigation._resolve_root` for `TortoiseSDK._list_sources`) permutes
    only prose — the set of `(file, line)` pairs is unchanged and every locus is still right for its
    own row — so it stayed green through arms 1-3. Each bullet names its locus in backticks and then
    cites it; this binds the two, insert-invariantly (no line number is asserted here).
    """
    source = (REPO / _ENTITY_READS).read_text(encoding="utf-8")
    start = source.index(_ENTITY_READS_BLOCK_START)
    block = source[start : source.index(_ENTITY_READS_BLOCK_END, start)]

    table = {(module, line): locus for module, line, locus in _ENTITY_READS_ROUTE_CITES}
    modules = {module for module, _, _ in _ENTITY_READS_ROUTE_CITES}

    bullets = re.split(r"(?m)^\s*#\s+\* ", block)[1:]
    assert len(bullets) >= 6, f"expected the enumeration's bullets, parsed {len(bullets)}"

    wrong: list[str] = []
    for bullet in bullets:
        name = re.search(r"`([A-Za-z_][A-Za-z0-9_.]*)`", bullet)
        cite = re.search(r"([A-Za-z_][A-Za-z0-9_/.\-]*\.py):(\d{2,})", bullet)
        if not name or not cite:
            wrong.append(f"bullet without a `name` + `file:line` pair: {bullet.strip()[:70]!r}")
            continue
        hits = _entity_reads_module_for(cite.group(1), modules)
        if len(hits) != 1:
            wrong.append(f"`{cite.group(1)}` matches {sorted(hits) or 'no table module'}")
            continue
        locus = table.get((hits[0], int(cite.group(2))))
        if locus is None:
            wrong.append(f"{hits[0]}:{cite.group(2)} is cited but is not a graded table row")
            continue
        named = name.group(1)
        # ⛔ Only the EXACT locus, or the cited file's own module stem in front of it. A bare
        # `endswith("." + locus)` let any prefix through: `TortoiseSDK._resolve_root` -- a locus that
        # exists nowhere -- stayed green.
        stem = _entity_reads_module_stem(hits[0])
        if named not in (locus, f"{stem}.{locus}"):
            wrong.append(
                f"prose names `{named}` but {hits[0]}:{cite.group(2)} is `{locus}` "
                f"(accepted forms: `{locus}` or `{stem}.{locus}`)"
            )

    assert not wrong, "the prose binds a locus name to an address that is a different locus:\n" + "\n".join(wrong)
