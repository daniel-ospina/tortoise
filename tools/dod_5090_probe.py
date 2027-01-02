"""#10465 — the read-only instrument that scores `#5090`'s four DoD bullets.

**Why this exists.** `#5090`'s epic body has never been re-verified since it was
written. Three of its four `Definition of done` bullets have had work land
beneath them (`#4997`, `#4999`, `#5407`, `#5008` all CLOSED) while the body still
says *"there is no rule saying what deserves an embedding. That absence **is**
the epic"* — a sentence the tree contradicts (`tortoise/embed_gate.py`).
The stale-flag class this repo has already paid for once is exactly this: an
epic whose state nobody can read, and a reader forced to guess. This tool is the
instrument that ends the guessing — it MEASURES, it never changes a gate.

⛔ **This module is read-only and must stay so.** It imports the gates to score
them; it never writes a graph property, never flips a flag, and never creates an
index. `#10465`'s scope is measurement plus the epic body's own text; a bullet
that scores `NOT MET` is a FINDING to file, never a fix to smuggle in here.

## The four bullets and how each is scored

`#5090` `## Definition of done` states, verbatim:

1. *"A stated, enforced rule for what earns an embedding."*
2. *"No vector is stored without a path to query it."*
3. *"A fallback query reports the fallback."*
4. *"V1 is decided and implemented."*

Each row is `MET` / `PARTIAL` / `NOT MET` **with a command and its observed
output** — a bullet without a command is unscored, not met. The scoring is
deliberately mechanical so a later lane re-runs it instead of re-reading prose:

| bullet | the command | what makes it `MET` |
|---|---|---|
| 1 | `uv run python tools/dod_5090_probe.py --json` (reads the two gate modules + counts the write seams that reach the gate) | a stated predicate exists, ONE rule set (identity, not a copy), AND every embedding write path reaches it with the gate ON by default — where "by default" is read **per surface** and is `True` only when every EXISTING deployment surface arms it (`#11455`; see below) |
| 2 | same (`written labels ⊆ served labels`) | every label a write path embeds is one `run_vector_query` serves |
| 3 | same (forces all three mechanisms through `run_vector_query`) | `index` / `scan` / `scan_fallback` are distinguishable in the caller's trace |
| 4 | same (searches for a V1 ruling) | **`MET` is unreachable here**: the bullet is *decided **and implemented***, and this row cannot measure implementation — a record at most carries it to `PARTIAL`, and no record is `NOT MET` |

⚠️ **Bullet 1's `PARTIAL` is the honest answer at HEAD and it is not a bug
report.** The rule is stated (`tortoise/embed_gate.py::embedding_verdict`) and
wired at exactly one seam (`tortoise/embeddings.py::encode_for_row`, reached by
all five entity writers), but its enforcement is behind `TORTOISE_EMBED_GATE`,
which is **unset in every shipped configuration** — so at default the epic's
`enforced` half is an opt-in, not the operative rule of the write path. `#5008`
chose that ordering on purpose (*"the rate effect is measurable before it is
trusted"*); the instrument records the consequence rather than re-deciding it.
⛔ **`#11455` re-cut the "by default" half, and the sentence above was already
stale when it was written.** `#11445` armed the flag in `.env.example`, so the
any-surface bool this row used to publish read `True` while the surface
`docker compose up` actually consumes (`docker-compose.yml`, which passes an
explicit `environment:` and declares no `env_file:`) set nothing. The row now
reads the DEPLOYMENT subset (`DEPLOYMENT_SURFACES`) and publishes every surface's
state, so a reader can tell a measured `True` from one armed TEMPLATE. On the
tree that change landed in, every deployment FILE — `docker-compose.yml`,
`Dockerfile.hosted`, `Dockerfile.selfhost` — is silent, so row 1 goes back to
`PARTIAL`, which is the reading `#11086` item 4 must not be ticked over.

⛔ **`#12022` widened that DEPLOYMENT subset, because it had two real channels
missing.** `fly.toml`'s `[env]` table and the image's `entrypoint.sh` both shape a
deployed process's environment and were outside the walk, so "every existing
deployment file is armed" named a population that excluded them. They are walked
now — and, like the image build files, they are DISCOVERED from the manifests
rather than listed (see `DEPLOYMENT_SURFACES`), which is the part that keeps the
NEXT channel from being missed the same way. On the tree that change landed in
all five deployment files were still silent, so the stricter walk CONFIRMED row
1's `PARTIAL` instead of moving it — and `#11445`/`#12926` then ARMED those same
five (`docker-compose.yml`, `fly.toml`, `Dockerfile.hosted`, `Dockerfile.selfhost`,
`entrypoint.sh`), so row 1 reads `MET` on this tree. `.env.example` was armed by
`#11445` too, but it is not one of the five: nothing deploys a template.

⚠️ The image surfaces inside that population are graded PER LINE (`_assigned_value`),
with no build-stage model — `tools/embed_switch_gate.py` is the stage-aware reader
(`_dockerfile_env`), so on a MULTI-stage `Dockerfile` the two readers would disagree
and this one would credit a builder-stage `ENV` the shipped image never receives.
Both Dockerfiles here are single-stage, which is why they agree today; if a
multi-stage build lands, grade these surfaces through that reader rather than
re-deriving the stage rule here.

## §12.2a — the distinct-predicate count

`STORAGE-ARCHITECTURE.md` §12.2a forbids *"a second, independently-derived rule
set"* for `EMBED`. The instrument counts the **predicates that can answer
`NO-EMBED`**, mechanically: the modules that **own identifier patterns**
(`re.compile` at module scope) over the population `predicate_population()`
returns — the modules the gate **imports** (walked, so a new
`embed_rules.py` counts the day it exists) **plus** the seam modules that decide
whether the gate is consulted at all (`OWNERSHIP_ONLY`, scanned for their own
patterns with their imports NOT followed). The target is **1**,
`value_gate.identifier_only`, asked by `embed_gate.embedding_verdict` — which is
the ASK, not a second predicate, and must report the *shared* rule id. A second
pattern list is the drift the criterion exists to prevent, and it makes this
count read `2`.

⚠️ **Two ways the population can be right and the verdict still unearned,**
both closed here: a module that will not **parse** (or will not read) is a hole,
not a zero, so the verdict is `UNDETERMINED` rather than `MET`; and the seam that
**decides whether to consult the gate** cannot be reached by walking the gate's
own imports — an import makes the *importer* depend on the *importee* — so it is
scanned for ownership separately.

## The census — `stored` / `indexed` / `unindexed` per label

`#5090`'s premise figures (`12,657` embeddings, *"exactly ONE vector index"*) are
2026-09-24 numbers and are **not to be re-quoted**. `--census` re-measures them
on a **named graph** at a **timestamp**: per label, the label's embedding-bearing
node count (`stored`), whether the engine's catalogue holds a `VECTOR` index for
it (`indexed`), the unindexed remainder, and bytes — with the engine's own
per-index size counters reported **and labelled as blind** (§12.1a measured
`GRAPH.MEMORY USAGE`'s index share at 2.00 MB for 43.28 MiB, 21.6× under).

⛔ **A `stored`-only figure is the 2026-09-24 error repeated.** Both columns are
stated, or the label is `UNMEASURED`. Never `0`: an unreachable store and an
empty one are different facts, and `#5090` is a measurement issue whose whole
failure mode is a body that reads as measured without being measured.

⛔ **The reads go through `GRAPH.RO_QUERY` and the labels are quoted.** A label
cannot be a query parameter and its value comes from the graph's own schema, so
it is quoted with the repo's one identifier rule
(`graph_key_restore._quote_identifier`) rather than concatenated raw; and the
read-only verb makes "this module stores nothing" the engine's rule instead of
this file's memory.

### …and WHICH `entity_type` values stop answering (`#11088`)

A row's `unindexed` count is not the surface consequence. The consequence is a
**set of `entity_type` values**, and the label→type relation is not one-to-one:
`security.entity_label` sends `document`+`source` to `:Source` and
`point`+`operator` to `:Point`. So every row carries
`affected_entity_types` (derived from `VALID_ENTITY_TYPES` through that one
translation) and `removal_changes_query_results`, and the census carries a
top-level `surface_consequence` naming the MCP tools and REST route that can
hand `entity_type` to the vector leg — **derived from
`tool_registry.TOOL_REGISTRY` AND the handlers' own bodies (an AST scan of
`tortoise/mcp_server.py`), not listed here**, so the consequence tracks the
surface instead of a copy of it. ⛔ Both sources are load-bearing and neither is
redundant: the registry binding alone names one tool where the surface has two —
`tortoise_update_point` and `tortoise_update_entity` both bind `update_knowledge`,
and the handler scan is what separates them.

⛔ `surface_consequence["requested_not_performed"]` is `True` because this
instrument **reports**; the removal is an MCP/SDK surface change and needs the
owner's approval BEFORE it is implemented (`AGENTS.md`). There is no flag on
this tool that removes anything.

⛔ **Row 1 reads the PRODUCT'S DECLARED WRITER REGISTER (`#11444`).**
`tortoise/embed_writer_register.py` (`#11085`) is where an exception to "every
embedding write routes through the gate" is NAMED with an owning issue —
reading (b), recorded on `#11085`. Until `#11444` this instrument only mentioned
that file in comments, so a named `exempt` writer and a real `bypass` were the
same string to it and DoD row 1 could never reach `MET`.

What the register IS for here: it CLASSIFIES the population, it does not replace
it. The over-inclusive AST enumeration is still printed in full. What the
register is NOT: the measurement. A different question — *does every writer
route through the gate?* — is still answered from source, because a declaration
is the product ACCEPTING an exception, never the instrument proving there is
none.

⛔ **EXACTLY WHAT A REGISTER EDIT BUYS — the precise contract, because the loose
version of this paragraph was false for the case that matters.**

* A name with **no writer behind it in the population row 1 scores** is STALE and
  HOLDS the row (the same "unused suppression" contract ESLint enforces with a
  non-zero exit). That is what a name for a writer **the product does not have**
  always is — and it is also what a name becomes once that writer is FIXED to
  route through the gate, so a declaration does not quietly accumulate: delete
  it then, because an unused exemption is a stale one. It is NOT what naming a
  LIVE outside-gate writer is — that is the next bullet, and it greens the row.
* A `bypass` class, any class outside the vocabulary, or a declaration carrying
  no owning issue (`#<n>`) HOLDS the row: the first two are a DEFECT, and an
  acceptance with no owner behind it is not an acceptance. An unreadable or
  malformed register holds it as `UNMEASURED`.
* A `recognised_producer` claim is CORROBORATED against the writer's own body
  (the seams `route_calls()` reads from the register, matched **by callee
  NAME** — the register exports names, not objects), and every `reason` must
  cite the writer ITSELF rather than another function's evidence.
* ⛔ **Naming a LIVE writer that discovery DOES find outside the gate greens the
  row — `exempt` included.** That is reading (b) doing its job: *"a named,
  accepted exception in the product"* IS the acceptance. Nothing corroborates an
  `exempt` entry beyond its citation, because "this writer stores no live
  vector" (or "stores one under a ruling") needs data flow to falsify, which
  this instrument refuses to guess at. **So `MET` on this row means** *every
  writer discovery finds outside the gate is gated or NAMED* — **never** *no
  writer bypasses*. `tortoise/embed_writer_register.py` is PRODUCT CODE that
  needs review; it is not a suppression file anyone may append to.

⛔ And the residual on the other side of the same row, which the register's own
docstring refuses to let `MET` absorb: a writer discovery classes `gated`
(`tortoise.sdk::create_point`, `::update_point`) may still store a caller-supplied
`embedding` VERBATIM by a recorded decision (PR `#3018` review P2). This row
measures the WRITER population; it never claims every stored vector was decided
by the rule. `ROW_SCOPE_NOTE` carries that sentence into the row's evidence, so a
reader quoting the verdict cannot read it as a closure proof.

Usage::

    uv run python tools/dod_5090_probe.py                     # the four rows
    uv run python tools/dod_5090_probe.py --json              # same, machine-readable
    uv run python tools/dod_5090_probe.py --census \\
        --uri docker://:pw@localhost:6379/<graph> --graph <graph>

Exit status: `0` when the instrument ran (whatever the verdicts — a red row is a
successful measurement), `2` when the instrument itself could not measure:
a gate module it scores will not import, a `--census` URI whose engine has no
index API, or a census whose catalogue read came back `UNMEASURED`. Never a
verdict-derived code: a caller must not be able to read `NOT MET` as "the tool
failed".
"""

from __future__ import annotations

import sys

#: `#5128`'s contract, applied to THIS entry point: refuse an interpreter older
#: than the floor BEFORE any other import. The guard must also be PROTECTIVE
#: rather than documentary — nothing below may use 3.12-only SYNTAX, or the file
#: would die in the tokenizer and never reach this statement. That is why the
#: two nested same-quote f-strings in `score_rule_bullet` are built as plain
#: locals: PEP 701 (`f"…{d['at']}…"` inside a `"`-delimited f-string,
#: https://peps.python.org/pep-0701/ — *Python-Version: 3.12*, "quote reuse")
#: cannot be tokenized before 3.12. ⛔ NO TEST PINS THE GUARD BELOW any more: the
#: #14544 B-arm cut deleted `test_the_tool_parses_under_the_floor`, which was the arm
#: that read this file back (review F2). The guard below is the check — a regression
#: to 3.12-only syntax now surfaces as this file failing to import, not as a red pin.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/dod_5090_probe.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/dod_5090_probe.py`"
    )

import argparse
import ast
import contextlib
import functools
import json
import os
import re
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

VERDICTS = ("MET", "PARTIAL", "NOT MET")

#: `#5090`'s four bullets, verbatim from the epic body. Held here so the table
#: cannot silently score a re-worded bullet. ⛔ The arm that read them back
#: (`tests/test_dod_5090_probe.py::test_the_four_bullets_are_scored_verbatim`) went
#: with the #14544 B-arm cut (review F2), so nothing compares these strings to the
#: epic body now: the epic body is the source of truth and this tuple is a COPY of it.
BULLETS: tuple[str, ...] = (
    "A stated, enforced rule for what earns an embedding.",
    "No vector is stored without a path to query it.",
    "A fallback query reports the fallback.",
    "V1 is decided and implemented.",
)

#: The one predicate §12.2a permits, and the module that owns its patterns.
PREDICATE_MODULE = "tortoise/value_gate.py"
PREDICATE_NAME = "value_gate.identifier_only"

#: The one enforcement seam. Every embedding write path must reach THIS
#: function, not the raw primitive — the seam `#5008` built.
SEAM = "tortoise/embeddings.py::encode_for_row"

#: The command that produced a census row — printed WITH the row, so a figure
#: quoted into an epic body carries the way it was produced (#10465 target 1:
#: "a bullet without a command is unscored").
CENSUS_COMMAND = (
    "uv run python tools/dod_5090_probe.py --census "
    "--uri docker://:pw@host:6379/<graph> --graph <graph>"
)


@dataclass
class Row:
    """One scored bullet: verdict + the command that produced it + its output."""

    bullet: int
    text: str
    verdict: str
    command: str
    observed: str
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {VERDICTS}, got {self.verdict!r}")


# ── Bullet 1 — "a stated, enforced rule" ───────────────────────────────────


#: The GATED seam (`#5008`). A write path that embeds a row must reach it.
SEAM_CALL = "encode_for_row"

#: `#13447` — the ONE derive-and-encode seam, reached as a MODULE-QUALIFIED call:
#: `derived_embedding.encode(...)` (the live write and the graph folds) and
#: `derived_embedding.derive_row(...)` (the `record-restore` rebuild).
#:
#: ⛔ WHY IT IS CREDITED AND WHY IT IS NOT CREDITED BY BARE NAME. That module IS
#: the gate: `encode` is exactly `embeddings.encode_for_row(text, width,
#: bounded=…)` plus a per-write memo, so a caller that reaches it has reached the
#: gate, and a census that could not see it would report the four derived folds as
#: `unresolved_write` — i.e. it would demand declarations for writers that ARE
#: gated (the false-block direction) and, worse, would stop counting them as gated
#: writers at all (`#12020`'s fail-open direction, one seam removed). But `encode`
#: is a GENERIC name: `client.encode(x)` is a different function, which is exactly
#: why `_named_callees` refuses a `func.attr` for alias resolution. So the
#: RECEIVER is resolved to this module through the writer's own import aliases and
#: only the call names below are accepted on it.
SEAM_MODULE = "derived_embedding"

#: The call names accepted on :data:`SEAM_MODULE` as a reach of the gate.
SEAM_MODULE_CALLS: tuple[str, ...] = ("encode", "derive_row")

#: The ungated primitives that ALSO produce a stored vector. `encode_for_store`
#: is documented as the reads/backfills/repairs primitive (so its callers are
#: `producer`, not `writer`), but `compute_session_embedding` feeds the session
#: `:Event` writers — a write path that never touches the gate. Both are
#: measured, because "a NEW writer that calls the raw primitive instead" is
#: invisible to a map that only ever looks for the gated call (this tool's own
#: review found exactly that: `session_indexer.main` and
#: `sdk._session_embedding` embed while containing neither gate symbol).
UNGATED_CALLS: tuple[str, ...] = ("encode_for_store", "compute_session_embedding")

#: `MERGE (n:Label …)` / `CREATE (p:Label …)` — the label the WRITE names.
#: ⛔ A `MATCH` is a read, so it is deliberately NOT in this pattern. Counting it
#: was the comment/code disagreement review round 17 found (the comment said
#: MERGE/CREATE while the pattern also took MATCH), and the direction it fails
#: is the bad one: on the module-stem fallback a `MATCH (n:Point)`-shaped read is
#: the one path that can RESOLVE a label the writer never writes. Dropping it can
#: only turn a resolved label into `UNKNOWN(two labels: …)` / `UNKNOWN` (a false
#: `PARTIAL`, the safe direction), and it moves no label on this tree.
_NODE_LABEL = re.compile(r"(?:MERGE|CREATE)\s*\(\s*(\w+)\s*:\s*(\w+)")

#: An embedding WRITE — a Cypher property assignment or the clause helper.
_EMBED_WRITE = re.compile(
    r"(?:\w+\.embedding|(?<![\w.])embedding)\s*=|set_embedding_clause\("
)

#: The SECOND write shape: a CONTAINER KEY, `record["embedding"] = …` /
#: `p['embedding'] = …`. It puts a vector into a props/journal dict rather than
#: onto a graph property, so every alternate in `_EMBED_WRITE` misses it.
#: ⛔ It was INVISIBLE until `#11274` (found by `#11085`'s review, P2): a new
#: writer using this shape added NOTHING to the population, so the register's
#: "an undeclared writer cannot bypass silently" guard stayed green — the exact
#: hole `#11085` exists to close. The live instances it was missing are the
#: four named in `tortoise/embed_writer_register.py`'s container-key bullet
#: (`api::add_point`, `consistency::_graph_fingerprint`, `sdk::_index_gate_read`,
#: `sdk::_write_capture_turns`). ⚠️ `sdk._journal_event_raw_write` uses the same
#: container key but was ALREADY in the population for a different reason (the
#: `embedding=None` in its SIGNATURE matches `_EMBED_WRITE`), so it is not
#: evidence that the shape was seen.
#: Decided on the AST (`_writes_an_embedding`), NOT as an `_EMBED_WRITE`
#: alternate: a regex reads raw SOURCE, so `["embedding"] =` as a pattern also
#: matches PROSE quoting the shape, and this shape is exact enough to decide.
#: The MAP-MERGE shape (`SET n += $p`) stays deliberately OUT: whether the merged
#: map carries a vector is DATA FLOW, not syntax — 60 functions merge props and
#: almost none can carry one, so a syntactic rule here would force dozens of
#: declarations that assert nothing. That residual is named instead of guessed
#: (`UNDECIDABLE_WRITE_SHAPES`) and is why `sdk._update_entity` carries the NAMED
#: `#4094` exemption rather than being read as "no write".
_EMBED_CONTAINER_KEY = "embedding"

#: The clause BUILDERS whose name a writer can reach through an IMPORT ALIAS (`from
#: tortoise.vector_write import set_embedding_clause as _set`). Named as data so `_import_aliases`
#: can resolve an alias to the primitive it names — the same set `_EMBED_WRITE` matches by text plus
#: `clear_then_set_prefix`.
#: ⛔ CORRECTED (`#12020` review round 7): this used to say the clear guard "renders the clear-then-SET
#: pair and therefore stores too". It does not — `tortoise/vector_write.py::clear_then_set_prefix`
#: returns `FOREACH (… | REMOVE <alias>.embedding)` and emits no `SET`. It is kept in this tuple
#: anyway, and the reason is deliberately the weaker one: an alias that resolves to the clear guard
#: means the writer is operating on the vector property, and NOT resolving it would drop such a
#: writer out of the population entirely (the fail-OPEN direction `#11274` exists to close). The cost
#: is a declared RESIDUAL — a writer whose only vector-related call is the clear guard is reported as
#: `unresolved_write` and therefore owes a declaration it cannot honestly write, since the truthful
#: disposition (`no-live-vector`) is refused by the guard's own store-marker scan (⚠️ that
#: constant lived in `tests/test_embed_writer_register.py` (DELETED by `#14948` wave 2 as a census
#: pin) and is now `_STORE_MARKERS` in `tests/test_embed_writer_register_contract.py` — NOT in the
#: register, because `tests/` is not
#: shipped in the wheel, so a lane sent to `tortoise/embed_writer_register.py` will not find it; the
#: register states the rule it enforces, the suite holds the table). No such
#: writer exists on this tree (population 32; every caller of the helper carries another signal),
#: so the residual is recorded rather than repaired. Repairing it means dropping the name from this
#: tuple AND from `_STORE_MARKERS` together, and re-measuring the population.
#: ⛔ WHY AN ALIAS NEEDS THIS AT ALL (`#11274`): discovery decides a write from the writer's own
#: SOURCE TEXT and its CALL NAMES. An aliased import renames BOTH, so the writer below was invisible
#: to BOTH passes — not discovered, not reported, silently absent from the population the register
#: is scored against:
#:
#:     from tortoise.vector_write import set_embedding_clause as _set
#:     def _w(proj):
#:         return proj.g.query("MATCH (n:Point) SET n += $p", {"p": _set("n")})
#:
#: It is decidable (`ast` sees the `ImportFrom` binding), so it is DECIDED rather than declared
#: blind — the fail-open direction is the one the register's claim cannot survive.
WRITE_CLAUSE_BUILDERS: tuple[str, ...] = ("set_embedding_clause", "clear_then_set_prefix")

#: The names an import can alias to something this instrument must still resolve — the clause
#: builders above plus the gate seams. Built once, not per call.
#: ⛔ `SEAM_MODULE` IS ENROLLED FOR THE BINDING, NOT FOR THE CALL (`#13447` review cycle 7, P2).
#: A *module* import has no call name to credit — `_named_callees`/`_callees` answer a `Name` or an
#: `Attribute`, and this one resolves to `_seam_module_calls` — so membership adds nothing to the
#: credit path. What it adds is a HOME for `_imports_that_REBIND` to test: without an entry, a
#: module import is a name no rule resolves, so `from tortoise import derived_embedding` bound
#: `derived_embedding` ambiguously and the receiver was decided by SPELLING alone. That is how a
#: parameter, a writer-local assignment, or a foreign `from other.pkg import derived_embedding` came
#: to be credited as the seam — the fail-open direction, because a credited reach is `gated`, which
#: is OUTSIDE `NEEDS_A_DECLARATION`.
_ALIASABLE_CALL_NAMES: frozenset[str] = (
    frozenset(WRITE_CLAUSE_BUILDERS) | {SEAM_CALL, SEAM_MODULE} | frozenset(UNGATED_CALLS))

#: The module each aliasable name actually LIVES in. ⛔ An `ImportFrom` from anywhere else binds a
#: different function that merely shares the name, and crediting it as the seam flips a writer that
#: never reaches the gate from `unresolved_write` (a declaration is owed) to `gated` (none is) — a
#: false PASS in the population rows 1-2 are scored on, i.e. `#11274`'s failure class re-created in
#: the opposite direction (#12020 review round 3). Both the package-absolute and the bare spelling
#: are accepted so a RELATIVE import (`from .embeddings import …`, `level > 0`) still resolves.
#: ⛔ THIS MAP GUARDS THE ALIAS PATH ONLY, and it is not a guard on the literal spelling (measured,
#: `#12020`): `_callees` credits a call by its NAME with no home check and no shadow check, so
#: `from thirdparty.lib import encode_for_row` then `encode_for_row(text)` is `gated` — the flip this
#: rationale describes is still one UN-ALIASED import away. Named in `UNDECIDABLE_WRITE_SHAPES`
#: ("literal seam spelling …") rather than papered over.
#: ⛔ AND THE TWO SPELLINGS ARE NOT SYMMETRIC ACROSS NAMES (`#12020`, measured). The names in this
#: map split by what CREDIT does to the writer:
#:   • `SEAM_CALL` — credit makes the writer `gated`, which is OUTSIDE `NEEDS_A_DECLARATION`. So an
#:     over-credit HIDES it: dropping a doubtful alias is the safe direction.
#:   • a clause builder / `UNGATED_CALLS` — the alias is the ONLY discovery signal (the text pass
#:     cannot see an aliased call), so dropping a doubtful alias makes the writer INVISIBLE
#:     (measured `{}`), which is the empty-map fail-open this module exists to close. There,
#:     over-credit is the safe direction.
#: ⛔ `_accepted_homes` is the one place that encodes the LEVEL split, and both its readers call it —
#: but it is NOT the only place this module encodes a credit direction. `_keep_shadowed_aliases`
#: answers a different question (does a REBINDING of the alias name remove the reach?) on a
#: different partition (`SEAM_CALL` dropped; `UNGATED_CALLS` dropped, where the writer falls to
#: `unresolved_write` if it has its own write clause and to `{}` — losing a `producer`, which owes
#: nothing — if it has none; `WRITE_CLAUSE_BUILDERS` kept). The two must not be "unified": a reader
#: who folds this bucket into `_accepted_homes`' would either hide writers or invent declarations
#: (`#12020` round 7 review P3).
_ALIAS_HOMES: dict[str, frozenset[str]] = {
    "set_embedding_clause": frozenset({"tortoise.vector_write", "vector_write"}),
    "clear_then_set_prefix": frozenset({"tortoise.vector_write", "vector_write"}),
    SEAM_CALL: frozenset({"tortoise.embeddings", "embeddings"}),
    "encode_for_store": frozenset({"tortoise.embeddings", "embeddings"}),
    "compute_session_embedding": frozenset({"tortoise.session_indexer", "session_indexer"}),
    # ⛔ A MODULE, so the accepted spellings are the ones a `from … import` can NAME — not the
    # module's own dotted path (`#13447` review cycle 7, P2). `_import_aliases` compares against
    # `ImportFrom.module`, so the two live shapes arrive as `"tortoise"`
    # (`from tortoise import derived_embedding`, `tortoise/**/*.py`) and `""`
    # (`from . import derived_embedding`, `cache_projection.py`) — a home set of
    # `{"tortoise.derived_embedding", …}` would match NEITHER and every real seam reach would drop
    # to `unresolved_write` (the false-block direction: declarations demanded of gated writers).
    # Anywhere else is a different object that shares the name, and `_imports_that_REBIND` counts it
    # as a rebinding — which is exactly what stops a foreign import being credited (P2's third row).
    SEAM_MODULE: frozenset({"tortoise", ""}),
}


def _accepted_homes(alias_name: str, level: int) -> frozenset[str]:
    """The `_ALIAS_HOMES` spellings a given import's `level` can legitimately name.

    ⛔ ONE definition, TWO readers: `_import_aliases` (does this import RESOLVE to the seam?) and
    `_imports_that_REBIND` (does it SHADOW the seam?). They were two copies of the same predicate
    once, and the `level` rule landed in only the first: measured, a writer-scope
    `from embeddings import encode_for_row as _enc` — a FOREIGN absolute module — was still read as
    "resolves to the seam" by the shadow reader, so it was not counted as a rebinding at all, the
    honest module alias it shadows survived, and the writer measured `gated` while reaching a
    different function (`unresolved_write` on `main`). That is the same two-copies leak this file
    already records for `_own_scope_bindings` (rounds 4/5), so the predicate is shared rather than
    restated.

    ⛔ THE LEVEL RULE BELONGS TO `SEAM_CALL` ONLY (`#12020`, measured — and applying it to every name
    was a REGRESSION that deleted writers). The names in `_ALIAS_HOMES` split by what CREDIT does:

      • `SEAM_CALL` — credit makes the writer `gated`, which is OUTSIDE `NEEDS_A_DECLARATION`, so an
        over-credit HIDES it. Dropping a doubtful alias is the safe direction, so the bare spelling
        is accepted only for a RELATIVE import (`level > 0`) and an absolute one must name the
        package.
      • a clause builder / `UNGATED_CALLS` — the alias is the ONLY discovery signal (the text pass
        cannot see an aliased call), so dropping a doubtful one makes the writer INVISIBLE. Measured
        `{}` for `from vector_write import set_embedding_clause as _set` where the level rule was
        applied uniformly and `unresolved_write` without it. There, over-credit is the safe
        direction and BOTH spellings are accepted, exactly as before.

    ⚠️ And it does NOT resolve package DEPTH: a subpackage's `from .embeddings import …` lands in
    `<pkg>.embeddings`, not `tortoise.embeddings`, and this predicate cannot tell — the walker is
    handed a root, not the importing module's package. Latent (measured `gated`; no
    `tortoise/**/embeddings.py` exists) and filed rather than guessed at here.
    """
    homes = _ALIAS_HOMES.get(alias_name, frozenset())
    if alias_name != SEAM_CALL:
        return homes
    return frozenset(home for home in homes if ("." not in home) == bool(level))

#: Write shapes discovery CANNOT decide, with the reason — named so the
#: register's claim can be scoped to the mechanism rather than wider than it
#: ⛔ That pin (`tests/test_embed_writer_register.py`)
#: was deleted by `#14948` (wave 2): the scope statement is now unbacked by any test.
UNDECIDABLE_WRITE_SHAPES: dict[str, str] = {
    "map-merge (`SET n += $p`)": (
        "whether the merged map carries an `embedding` is DATA FLOW, not syntax: "
        "60 functions in `tortoise/` merge a props map and almost none can carry a "
        "vector, so a syntactic rule would force dozens of declarations that assert "
        "nothing. There are TWO live instances, and they are dispositioned differently: "
        "`sdk._update_entity` carries the NAMED `#4094` exemption in the register, and "
        "`sdk._update_point` merges through `n += $props` in its promote arm while ALSO "
        "calling `encode_for_row` — so discovery classes it `gated` before any write "
        "predicate runs and it owes (and carries) no declaration (#11398)"
    ),
    # ── The SHALLOW-BINDING forms of an alias that the `ImportFrom` resolver does NOT reach ──
    # ⛔ `#12020` round 6. The alias bullet above closes `from … import X as Y`. These four are
    # the same decision expressed other ways, they are BLIND today, and each is MEASURED (`{}` =
    # absent from the population, `gated` = owes nothing) rather than inferred — the register's
    # claim must not be read as "every aliasing spelling is resolved". ⛔ The pin
    # (`test_the_alias_forms_discovery_still_cannot_see_are_named` in
    # `tests/test_embed_writer_register.py`) was DELETED by `#14948` (wave 2), so the naming
    # below is no longer held to the measurement: a shape that stops being blind, or a name
    # that is dropped, now reds nothing.
    "assignment alias (`_set = set_embedding_clause`) ": (
        "a bare `Name` bound from an imported name is the same DECLARED symbol as the `as` form, "
        "but `_import_aliases` reads only `ast.ImportFrom`, so the writer below is ABSENT from the "
        "population (measured `{}`) and no register row can ever be owed for it:"
        "\n\n    from tortoise.vector_write import set_embedding_clause"
        "\n    _set = set_embedding_clause"
        "\n    def w(proj):"
        "\n        return proj.g.query(\"MATCH (y) SET y += $p\", {\"p\": _set(\"y\")})"
    ),
    "assignment alias for the GATE (`_enc = encode_for_row`)": (
        "the same shape reached at the seam instead of a clause builder: measured `{}` — the "
        "writer is absent, so the row that says no write path embeds outside the gate cannot see "
        "this one at all. Named rather than assumed absent."
    ),
    "module-qualified builder (`vw.clear_then_set_prefix`) ": (
        "`import tortoise.vector_write as vw` then `vw.clear_then_set_prefix(\"n\")`: measured "
        "`{}`. The TEXT pass knows only the literal spelling `set_embedding_clause(`, which is why "
        "the SECOND clause builder is invisible in this form even unaliased."
    ),
    "`global` rebinding of an alias inside a nested scope": (
        "`global _enc` + `_enc = lambda …` inside a nested `def` rebinds the module alias for the "
        "whole writer, and the own-scope rule cannot see it: measured `gated` — the DANGEROUS "
        "direction, because `gated` is outside the guard's population, so the writer owes no "
        "declaration while never reaching the gate. ⛔ The KEYWORD is not the mechanism: "
        "`globals()[\"_enc\"] = lambda …` from the nested scope rebinds the module binding by the "
        "other route and measures the SAME `gated`, so this entry is about writing the module "
        "binding from a nested scope by ANY route, not about the statement."
    ),
    # ⛔ `#12020` round 6 review (P3) — the ENCLOSING-scope axis, fifth blind spelling. Not a
    # regression (`main` missed the nested writer too), but the register's alias bullet reads
    # unqualified, so the residual is NAMED here rather than left to be inferred from it.
    "closure-scoped alias (`def factory(): from … import encode_for_row as _enc; def w(): …`)": (
        "the alias is imported in the ENCLOSING function and called in a NESTED one: "
        "`_import_aliases` reads the MODULE and the WRITER's own scope only, so the nested writer "
        "is never resolved and never discovered — measured `{}` for it — while the call walk "
        "descends into the nested body and classes the ENCLOSING function `gated` (measured "
        "`{'tortoise.m::factory': 'gated'}`). A writer that stores nothing therefore stands in the "
        "population in place of the one that does. Naming the form is the honest statement: "
        "closing it means threading the ENCLOSING chain through both the alias map and the "
        "discovery walk — a widening of the model, not a spelling. ⛔ Was pinned by "
        "`test_the_alias_forms_discovery_still_cannot_see_are_named`, DELETED with "
        "`tests/test_embed_writer_register.py` by `#14948` (wave 2): the naming below is "
        "no longer held to a measurement."
    ),
    # ⛔ `#12020` — the REACHABILITY axis, which NONE of the entries above covers (they are scope,
    # spelling and data-flow residuals between them, so naming this one "the" other axis would
    # mis-taxonomise the rest). Found by re-measuring the round-7 fix at `b9a92e901a` rather than by
    # reading it: the scope threading is correct and the shape below is what it does not cover.
    "never-run call (`def`, `lambda`, class-body method, or an unreachable own-scope statement)": (
        "a seam call the writer never RUNS — in a nested scope that is never entered, or behind an "
        "`if False` / `while False` / a statement after `return` in the writer's OWN scope: the "
        "call never executes, so `w` reaches no gate and `unresolved_write` is what the rule wants — "
        "measured `gated`, i.e. outside `NEEDS_A_DECLARATION`, the DANGEROUS direction (the writer "
        "owes nothing while it reaches nothing). ⛔ AND THE HARM IS WIDER THAN A PHANTOM CREDIT: the "
        "`SEAM_CALL` branch is taken BEFORE the write predicate (`if SEAM_CALL in called: kind = "
        "\"gated\"`, then `elif set(UNGATED_CALLS) & called`), so a never-run seam call MASKS a LIVE "
        "ungated reach: a writer whose real `encode_for_store` write is fully ungated, plus one "
        "`if False: _enc(text, 384)`, leaves `NEEDS_A_DECLARATION` entirely (measured `ungated` → "
        "`gated`; the same composition with the dead call in a never-called nested `def` → `w` "
        "`gated`). For that composition the repaired verdict is therefore `ungated`, NOT "
        "`unresolved_write`, and this residual must not be described as only ever over-crediting a "
        "phantom. ⛔ THE AXIS IS REACH, NOT SCOPE, and this must not "
        "be read as \"own-scope reach is trustworthy\": an UNREACHABLE statement in the writer's "
        "own scope over-credits identically (measured, one shape per process: `if False:` → `w` "
        "`gated`, `while False:` → `w` `gated`, after `return` → `w` `gated`). All spellings "
        "measured the same way, one shape per process: a never-called nested `def` (`w` `gated`), "
        "a never-called `lambda` body (`w` `gated`), and a method of a class the writer defines "
        "and never instantiates (`w` `gated`) — which is why the entry names the CLASS of shape "
        "rather than one spelling. "
        "Distinct from `closure-scoped alias` above, which is about where the ALIAS binds; here "
        "the alias resolves correctly and only the REACH is wrong. Recorded rather than repaired "
        "for the AMBIGUOUS subset only: the three nested rows are decidable WITHOUT a call graph "
        "(their nested binding is never referenced in the writer's own scope, so a conservative "
        "\"do not descend into an unreferenced nested scope\" filter would close them), while "
        "the returned / passed-by-reference / called-only-from-another-nested-body subset needs "
        "one — `getattr` among the ways in — which is why the sibling `#11337` arm DECLARED its "
        "bound at name-resolved calls only (that arm's own `DECLARED BOUND (#11337)` note) rather "
        "than guessing past it; its recorded failure was a resolved call READ AS a by-reference "
        "reach, i.e. an over-claim in the report, not a closure broken by guessing. The "
        "conservative filter is "
        "therefore the recorded repair path, not a claim. The two bounding controls hold and are "
        "pinned in `ALIASED_IMPORT_SHAPES` (`honest_closure_still_credits_the_gate`, "
        "`plain_control`): a writer with NO seam reach is `unresolved_write`, and the honest "
        "CLOSURE the writer does call keeps its `gated`."
    ),
    # ⛔ `#12020` — the SPELLING axis, and the widest one: on the literal path the gate credit is
    # NAME-BASED, so neither the shadow model nor `_ALIAS_HOMES` is ever consulted.
    "literal seam spelling (`encode_for_row`) bypasses the shadow model and `_ALIAS_HOMES`": (
        "the caller builds its reach set as `_callees(node) | {aliases[name] for name in "
        "_named_callees(node)}`, and `_callees` returns a call's `id`/`attr` with NO home check "
        "and NO shadow check. Both guards therefore constrain the ALIASED spelling only, so the "
        "same three shapes measure OPPOSITELY depending on a cosmetic `as`: a writer-local "
        "`encode_for_row = lambda` REBINDING OF THE LITERAL NAME, a nested `def helper(…)` "
        "parameter, and `from thirdparty.lib import encode_for_row` all measure `gated` — owed "
        "nothing — while their aliased equivalents (the same three written `… as _enc`) measure "
        "`unresolved_write`, so the `as` is the only difference between the two columns. Measured, "
        "one shape per process. Pre-existing "
        "(`_callees` is byte-identical on `main`) and with NO live-tree instance: a latent "
        "spelling, not a landed bypass. Named rather than repaired because closing it means "
        "deciding, for a bare name, \"which binding does this call reach\" — the same call-graph "
        "question as the entry above, on the same walk — and getting that wrong manufactures "
        "declarations across the whole population (the cry-wolf direction). ⛔ An ATTRIBUTE call "
        "`other.encode_for_row(…)` reaches `gated` here too, which is why the register no longer "
        "says \"a bare call\"."
    ),
    "a builder alias ESCAPES as an argument or a default (the builder arm keys on the NAME "
    "being a call)": (
        "the aliased-CLAUSE-BUILDER credit in `_writes_an_embedding` asks whether the alias NAME "
        "appears as a bare `ast.Name` CALL, so a writer that PASSES the builder into a helper is "
        "discovered only when that helper's parameter happens to be spelled like the module alias. "
        "Measured on one fixture, only the callee parameter renamed — "
        "`def render(b, name): return b(name)` then "
        "`query(\"MATCH (y) SET y += $p\", {\"p\": render(_set, \"y\")})` — the writer is "
        "`unresolved_write` with the parameter spelled `_set` and ABSENT from the population with "
        "it spelled `builder`, `b` or `fn`; the same silence swallows "
        "`functools.partial(_set, \"y\")` then `f()` and `{\"b\": _set}[\"b\"](\"y\")`. "
        "`_EMBED_WRITE` cannot rescue any of them (`SET y += $p` is not in its pattern), so the "
        "aliased call really is the only signal — a writer ABSENT from the census owes no "
        "declaration at all, the fail-open direction `#11274` exists to close. Pre-existing "
        "(identical on `origin/main`) and with NO live-tree instance (population 32, unchanged). "
        "⛔ Named rather than repaired because the repair is a credit RULE, not a bug fix: crediting "
        "an escaped alias is measured population-neutral on `tortoise/` but it is over-credit by "
        "construction (any module that merely passes the builder around starts owing a "
        "declaration), and it must not be bolted on in the same change that REVERTED a "
        "shadow-aware arm for deleting writers — one identifier separates a correct credit from "
        "silence here (`builder_alias_PASSED_INTO_a_shadowing_nested_scope` pins the correct "
        "spelling), which is exactly why the blindness had to be named instead of assumed."
    ),
}


#: The comprehension forms, each of which introduces its OWN scope (#11389
#: review, P2). Named once so the walks that must agree about them cannot drift
#: apart — this definition lives HERE, ahead of its first reader, because the
#: own-scope walk below needs it (`#12020` round 6, measured: a comprehension
#: TARGET enrolled as a writer-scope binding deleted a real clause-builder
#: writer from the population, the exact fail-open `_locally_bound` exists to
#: avoid, one scope axis over).
_COMPREHENSION_NODES = (ast.ListComp, ast.SetComp, ast.DictComp,
                        ast.GeneratorExp)


#: Node types that OPEN A SCOPE. An import or a binding inside one is a fact about THAT scope, not
#: about the module or the enclosing writer — the axis along which the alias map leaked (#12020 r4).
#: ⛔ THE COMPREHENSIONS ARE SCOPES TOO (`#11389`'s finding, applied to this walk in `#12020` round
#: 6): `[_set for _set in rows]` binds `_set` for the element only, so counting it as a writer-scope
#: binding dropped the writer's module alias and — for a clause-builder alias — the writer itself:
#: measured `{}` for a body whose control is `unresolved_write`, and `_shadowed_names` already
#: skipped comprehension subtrees for exactly this reason. ⛔ One tuple, so `_walk_own_scope` and
#: `_comprehension_walrus_targets` cannot drift — but `_shadowed_names` is NOT a reader of it (it
#: spells its own scope test by hand), and that gap is how round 8 cycle 7 found two asymmetries
#: between the walks: `ast.Lambda` added by hand HERE, the PEP 572 containing-scope rule absent THERE.
#: ⚠️ A THIRD asymmetry is named, not closed, in `_walk_own_scope`'s docstring (`#12317`): the walk
#: yields a nested scope's NODE and skips its DEFAULTS, which PEP 572 binds in the enclosing scope —
#: so a walrus there can leave a writer `gated`. Disclosed there because closing it widens this
#: walk's readers, not because it is benign.
_NEW_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                    *_COMPREHENSION_NODES)


def _walk_own_scope(root: ast.AST):
    """`root`'s OWN scope: `ast.walk(root)`, stopping AT every nested `def`/`class`/`lambda`.

    ⛔ Round 3 fixed the fail-open where an aliased import was credited to a call it does not bind;
    round 4 measured the same leak one axis over — `_import_aliases(tree)` walked the WHOLE module,
    so an `ImportFrom` inside any function or class body became a module-level alias for EVERY
    writer (a SIBLING's import classed another writer `gated`, i.e. outside `NEEDS_A_DECLARATION`).
    Module-level `if`/`try`/`with` bodies are NOT scopes, so conditional imports still resolve.

    ⛔ A nested scope's NODE is yielded but its BODY is not, and that distinction is a binding fact
    rather than pedantry (`#12020` round 5): `def w(): def _set(): …` binds `_set` in `w`'s scope,
    while a PARAMETER of a nested function (`def helper(_set)`) binds only inside `helper` and must
    NOT shadow the writer's module alias — recording it deleted a real clause-builder writer from
    the population (see `_locally_bound` for the measured A/B).

    ⛔ NAMED RESIDUAL, NOT CLOSED HERE (`#12317`): a walrus in a nested `def`/`lambda` DEFAULT binds
    in the ENCLOSING scope (PEP 572; `symtable` puts it in this writer's locals), and this walk skips
    `args` for every nested scope node — so it never sees that rebind, and it is the reader that feeds
    `_locally_bound` → `_keep_shadowed_aliases`. ⛔ Do NOT read the sibling mention walk as covering
    this: the coverage is SPLIT, not one-sided. `_shadowed_names` walks a **lambda's** defaults
    unwidened, so for that spelling the two walks genuinely disagree (measured: the same shape is a
    suppressed by-reference mention THERE and an unseen rebind HERE); for a nested **`def`/`class`**
    default BOTH walks are blind — the def/class branch records only the NAME and `continue`s before
    any default walk — so there the two AGREE, and a fix for this issue must not assume the mention
    walk already handles it. Measured at this head: `_enc` bound by `from … import encode_for_row as
    _enc` then REBOUND in `f = lambda v=(_enc := print): v` leaves the writer **`gated`** (outside
    `NEEDS_A_DECLARATION`, i.e. HIDDEN) while never reaching the gate, whereas the equivalent plain
    rebind drops the writer from the census entirely. It is PRE-EXISTING on `main` `f33f5e2c32`
    (measured identical there, on both the lambda-default and def-default spellings), and closing it
    means walking the DEFAULTS of every nested `def`/`class`/`lambda` — a wider change than this
    PR's subject, hence the issue rather than a silent third asymmetry.
    """
    stack: list[ast.AST] = [root]
    while stack:
        current = stack.pop()
        yield current
        for child in ast.iter_child_nodes(current):
            if isinstance(child, _NEW_SCOPE_NODES):
                yield child  # the NAME binds in this scope; the body is another scope
                continue
            stack.append(child)


def _imports_that_REBIND(root_children) -> set[str]:
    """Local names an `import` statement binds to something that is NOT the seam it names.

    ⛔ `ast.alias` is excluded from the shadow set because the import is what CREATES the alias
    (`#12020` round 3) — right for the import that RESOLVES to the seam, wrong for one that
    REBINDS the same local name to another object (`#12020` round 6 review, P2, measured):

        from tortoise.embeddings import encode_for_row as _enc   # the seam alias
        def w(proj, text):
            import json as _enc          # rebinds `_enc` to the MODULE
            proj.g.query("MATCH (n:Point) SET n.embedding = $e", {"e": "x"})
            return _enc(text)

    Here `_enc(text)` reaches `json`, not the gate, but the module alias survived and the writer
    classed `gated` — OUTSIDE `NEEDS_A_DECLARATION`, so it stopped owing a declaration while never
    reaching the gate. `main` (no alias resolution at all) had it `unresolved_write`, so this is a
    REGRESSION the alias resolver introduced, and the safe direction is the one that owes.

    Only a binding that does not resolve is counted, so the honest `function_level_alias` shape —
    the import in the writer's own scope whose whole point is that it binds the call — is left
    alone. `import … as Y` always binds a MODULE (never the seam function), so every one of its
    aliases counts.
    """
    rebound: set[str] = set()
    for sub in root_children:
        if isinstance(sub, ast.Import):
            for alias in sub.names:
                if alias.name != "*":
                    rebound.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(sub, ast.ImportFrom):
            module = sub.module or ""
            for alias in sub.names:
                if alias.name == "*":
                    continue
                resolves = (alias.name in _ALIASABLE_CALL_NAMES
                            and module in _accepted_homes(alias.name, sub.level))
                if not resolves:
                    rebound.add(alias.asname or alias.name)
    return rebound


def _comprehension_walrus_targets(comp: ast.AST) -> set[str]:
    """`Name`s a WALRUS binds inside a comprehension — in the ENCLOSING FUNCTION (PEP 572).

    ⛔ The comprehension's own `for` TARGET is the other direction entirely, and the distinction is
    the round-6 lesson this file already carries: `[_set for _set in rows]` binds `_set` for the
    element only, so enrolling it as a writer-scope binding DELETED a real writer. A walrus inside
    the same comprehension is the opposite fact — PEP 572 puts its target in the containing scope —
    and the own-scope walk skips the comprehension BODY, so `[_enc := r for r in rows]` rebound the
    alias invisibly (measured `gated` where `main` had `unresolved_write`).

    A nested `def`/`class`/`lambda` inside the comprehension opens its own scope, so its walrus
    binds there and is not collected here; a NESTED COMPREHENSION is still the same containing
    scope, so it is descended into.
    """
    found: set[str] = set()
    stack: list[ast.AST] = [comp]
    while stack:
        node = stack.pop()
        if (node is not comp and isinstance(node, _NEW_SCOPE_NODES)
                and not isinstance(node, _COMPREHENSION_NODES)):
            continue
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            found.add(node.target.id)
        stack.extend(ast.iter_child_nodes(node))
    return found


def _own_scope_bindings(root: ast.AST) -> set[str]:
    """Every name `root`'s OWN scope binds — ONE implementation for both shadow walks.

    The module pass (`_scope_bound_names`) and the writer pass (`_locally_bound`) ask the same
    question at two heights, and they were two copies of the same twelve lines. That is exactly how
    the round-4/round-5 leak survived in one copy while the other was fixed, so they share this
    body: a case added here is added to BOTH, and a case that should differ cannot silently differ.
    """
    bound: set[str] = set()
    for sub in _walk_own_scope(root):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
            bound.add(sub.id)
        elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(sub.name)  # the NAME binds here; the body/arguments are another scope
        elif isinstance(sub, ast.arg):
            bound.add(sub.arg)
        elif isinstance(sub, ast.ExceptHandler) and sub.name:
            bound.add(sub.name)
        # ⛔ `#12020` round 6 review (P2): the three binding forms the walk did not know about, each
        # measured `gated` at that head where `main` had `unresolved_write`.
        elif isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name:
            # `case {"k": _enc}:` / `case [*_enc]:` — a capture binds HERE, in the function scope.
            bound.add(sub.name)
        elif isinstance(sub, ast.MatchMapping) and sub.rest:
            bound.add(sub.rest)  # `case {**_enc}:`
        elif isinstance(sub, _COMPREHENSION_NODES):
            bound |= _comprehension_walrus_targets(sub)
        elif isinstance(sub, (ast.Import, ast.ImportFrom)):
            bound |= _imports_that_REBIND([sub])
    return bound


def _scope_bound_names(root: ast.AST) -> set[str]:
    """Names bound in `root`'s OWN scope (nested scopes excluded) — what shadows an import alias.

    The rule `_locally_bound` applies to a writer, at module scope: `import … as _enc` followed by a
    module-level `_enc = lambda …` (or a module-level `def _enc(…)`) means `_enc` no longer names the
    imported object. ⚠️ The `def` form was NOT seen at round 4 — `_walk_own_scope` skipped nested
    scope NODES entirely, so a module-level `def` rebound a seam alias invisibly and the writer
    stayed `gated` (`#12020` round 5).

    ⛔ `ast.alias` is not counted as a shadow BY DEFAULT — the import is what CREATES the alias —
    but an import that binds the local name to something OTHER than the seam it names IS a shadow
    (`_imports_that_REBIND`, `#12020` round 6 review P2).
    """
    return _own_scope_bindings(root)


def _lambda_body_bindings(body: ast.AST) -> frozenset[str]:
    """Names a lambda BODY binds in the LAMBDA's own scope — the walrus targets (`#12182` review).

    PEP 572 puts a walrus target in the scope that contains it, so one inside the lambda body is the
    lambda's local, not the enclosing method's. A NESTED lambda is its own scope again (its defaults
    are evaluated where it sits, so they are walked), and a comprehension's walrus binds in the
    containing scope — which for a comprehension inside this lambda is this lambda, so its targets
    are collected rather than skipped.
    """
    out: set[str] = set()
    stack: list[ast.AST] = [body]
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Lambda):
            stack.extend(n.args.defaults)
            stack.extend(d for d in n.args.kw_defaults if d is not None)
            continue
        if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
            out.add(n.target.id)
        stack.extend(ast.iter_child_nodes(n))
    return frozenset(out)


def _alias_credit_rank(name: str) -> int:
    """How much a credited alias HELPS the writer stay visible — higher is safer (`#12020` round 8).

    The rank is `_import_aliases`' collision rule: when one local name resolves to two primitives,
    the resolution must not depend on source order, so the higher rank wins.
    ⛔ The SAME rank also arbitrates the MODULE↔WRITER merge in `_embedding_writers`
    (`#12020` round 8 cycle 5), where the two candidates are not siblings in one map and neither is
    necessarily LIVE — so a DEAD higher-rank binding beats a LIVE lower-rank one. Liveness is not
    statically knowable (`if TYPE_CHECKING:` is the idiom that made the point), so the rank decides.
    ⛔ What that buys, stated as measured rather than as a bound (round 8 cycle 7, P3): rank 0 always
    loses, so no collision can HIDE a writer behind `gated`. Ranks 1 and 2 are never worse than
    that — but they are not always inside `NEEDS_A_DECLARATION`: an `UNGATED_CALLS` winner carries
    `ungated` (inside) when the writer also writes, and `producer` (outside) when it does not,
    which is a lateral move out of `gated` rather than a hide.

    * 2 — `WRITE_CLAUSE_BUILDERS`: the alias is the ONLY discovery signal, so the writer is
      discovered and owes a declaration.
    * 1 — `UNGATED_CALLS`: `ungated` (INSIDE `NEEDS_A_DECLARATION`) when the writer also writes,
      `producer` (OUTSIDE) when it does not — never worse than the `gated` the seam rank would give,
      but NOT an invariant that the writer ends up inside (the paragraph above measures it).
    * 0 — `SEAM_CALL`: `gated`, which is OUTSIDE `NEEDS_A_DECLARATION` — the only rank that can
      HIDE a writer, so it loses every collision.
    """
    if name in WRITE_CLAUSE_BUILDERS:
        return 2
    if name in UNGATED_CALLS:
        return 1
    return 0


#: Canonical order for the EQUAL-rank tie-break (`#12182` review P3). The rank decides the KIND; it
#: does not decide which of two same-rank names is credited — and that name is what is published as
#: `callee`/`callees`, which a `recognised_producer` route claim is re-derived from (#11444). Two
#: builders and two ungated calls share a rank, so a bare `>` left the credited NAME dependent on
#: source order (measured: `encode_for_store`+`compute_session_embedding` on one local name credit
#: a different one per order). This tuple makes the tie deterministic and independent of the walk.
#: ⛔ IT MUST CONTAIN EVERY `_ALIASABLE_CALL_NAMES` MEMBER — `_alias_preference` reads it by
#: `.index()` and its `except ValueError` arm is marked `# pragma: no cover` on exactly that
#: premise. `SEAM_MODULE` was enrolled as aliasable at `#13447` review cycle 7 without being added
#: here, so that premise was false and live code sat behind a "no cover" pragma; pinned by
#: `tests/test_dod_5090_probe.py::test_every_aliasable_name_has_a_canonical_order_entry`.
#: ⛔ `SEAM_MODULE` is LAST on purpose: both it and `SEAM_CALL` are rank 0 (both credit `gated`), so
#: an APPEND keeps the ordering that was measured before the enrolment and no published `callee`
#: moves. Reordering it ahead of `SEAM_CALL` would silently republish those names (`#11444`).
_ALIAS_CANONICAL_ORDER: tuple[str, ...] = (
    *WRITE_CLAUSE_BUILDERS, *UNGATED_CALLS, SEAM_CALL, SEAM_MODULE)


def _alias_preference(name: str) -> tuple[int, int]:
    """Sort key: rank first, then the canonical name order — so a TIE is order-independent too."""
    try:
        return (_alias_credit_rank(name), -_ALIAS_CANONICAL_ORDER.index(name))
    except ValueError:  # pragma: no cover - every aliasable name is in the tuple
        return (_alias_credit_rank(name), -len(_ALIAS_CANONICAL_ORDER))


def _import_aliases(*roots: ast.AST) -> dict[str, str]:
    """Local name -> the name it was IMPORTED AS, for the seams and clause builders (`#11274`).

    Both scopes a writer can import in: the MODULE (`from … import X as Y` at module level) and the
    WRITER'S OWN SCOPE (a function-level import). ⛔ OWN-SCOPE ONLY is what keeps those two apart
    from every OTHER scope in the file: an import in a SIBLING function is not this writer's reach,
    and crediting it classed a writer `gated` while it never reached the gate (#12020 round 4).
    ⛔ There is deliberately NO parameter that can widen this to the whole module: `own_scope_only`
    carried a `= False` default for one round, and a caller that forgot the argument silently
    re-created that whole-module walk (measured — the shape round 4 removed); it then survived as a
    `if own_scope_only else ast.walk(root)` arm no caller passed `False` to, which one keyword would
    have re-opened. A mandatory kwarg is a guard, an unreachable branch is a footgun (`#12020`
    round 7 review P3), so the branch is gone rather than documented.

    Only names in `WRITE_CLAUSE_BUILDERS`, `SEAM_CALL` and `UNGATED_CALLS` are resolved, and ONLY
    when the import's module is that name's real home (`_ALIAS_HOMES`): an alias of anything else
    says nothing about a vector write, and `from thirdparty.lib import encode_for_row as _enc`
    binds a different function that happens to share the name. ⛔ The first version of this docstring
    argued the widening could "only credit a reach, which is the fail-closed direction". That was
    wrong, and `#12020` round 3 measured it: crediting `SEAM_CALL` sets `kind="gated"`, and `gated`
    is OUTSIDE `NEEDS_A_DECLARATION` — so an over-credit HIDES the writer instead of exposing it.
    ⛔ For a GATE spelling, under-crediting is the safe direction (the writer stays
    `unresolved_write`, which owes a declaration) and over-crediting is the dangerous one — but that
    sentence is NOT general: for a CLAUSE BUILDER the alias is the only discovery signal, so
    dropping it DELETES the writer instead of demoting it (`_keep_shadowed_aliases` carries the
    split and the measurements).
    """
    found: dict[str, str] = {}
    for root in roots:
        for sub in _walk_own_scope(root):
            if not isinstance(sub, ast.ImportFrom):
                continue
            module = sub.module or ""
            for alias in sub.names:
                if alias.name not in _ALIASABLE_CALL_NAMES:
                    continue
                # ⛔ `level` decides WHICH spelling of the home can match (`#12020`). The BARE
                # spelling exists so a RELATIVE import (`from .embeddings import … as _enc`,
                # `level > 0`) still resolves, and only then is it this seam's home. An ABSOLUTE
                # import (`level == 0`) must spell the package: read level-blind, a foreign
                # top-level module merely named `embeddings` resolved to the seam and the writer
                # measured `gated` — owing nothing while reaching a different function (measured;
                # `unresolved_write` on `main`), the exact false PASS `_ALIAS_HOMES` exists to
                # prevent. Dropping a relative import is the safe direction; crediting a foreign
                # absolute one is the dangerous one. `_accepted_homes` is the ONE implementation
                # of that rule — `_imports_that_REBIND` asks the same question from the other side.
                accepted = _accepted_homes(alias.name, sub.level)
                if module not in accepted:
                    continue  # a same-named function from somewhere else is not this seam
                local = alias.asname or alias.name
                previous = found.get(local)
                # ⛔ ONE local name bound by TWO aliasable imports (`#12020` round 8 review P3). The
                # walk yields siblings LIFO, so a plain assignment kept the LEXICALLY FIRST binding
                # — and if that one was a GATE spelling that never runs (`if TYPE_CHECKING:`), the
                # live CLAUSE BUILDER it shares a name with was replaced by a gate reach and the
                # writer measured `gated` (outside `NEEDS_A_DECLARATION`, i.e. it stopped owing a
                # declaration; measured). Neither binding is a "rebinding" (`_imports_that_REBIND`
                # skips every import that RESOLVES), so no other rule sees the collision.
                # ⛔ ⛔ A BUILDER-ONLY preference is NOT a total order, and saying it was cost a P1
                # (round 8 cycle 4). It left `SEAM_CALL` vs `UNGATED_CALLS` — both NON-builder — to
                # the first-seen rule, which is source-order-dependent; and because the walk is LIFO,
                # "first-seen" is the lexically LAST binding, so the common idiom
                # `try: import encode_for_store as _a / except ImportError: import encode_for_row as _a`
                # resolved to the SEAM spelling that never runs and the writer measured `gated` —
                # HIDDEN. ⛔ That is NOT a "regression against `main`", which is what this comment
                # said and what `#12182`'s rebase review measured FALSE: `origin/main` at `f33f5e2c32`
                # has the BUILDER-ONLY preference only (the `previous not in WRITE_CLAUSE_BUILDERS and
                # alias.name in WRITE_CLAUSE_BUILDERS` test that this change deletes) and yields
                # `gated` for this same arm too. The ranked rule CLOSES a pre-existing
                # hide; it does not restore one.
                # ⛔ So the collision is decided by what the CREDIT DOES to the writer, highest wins,
                # independent of source order: builders (KEEP the writer, `unresolved_write`) >
                # `UNGATED_CALLS` (`ungated` INSIDE `NEEDS_A_DECLARATION` when the writer also writes,
                # `producer` OUTSIDE when it does not — `_alias_credit_rank`'s rank-1 bullet states
                # it; do not re-tighten it to a guarantee) > `SEAM_CALL` (`gated`, outside it — the
                # only rank that can hide a writer, so it loses every collision).
                # ⛔ `_alias_preference`, not a bare rank: two names can share a rank, and the tie
                # must not fall back to source order (round 8 cycle 8, P3).
                if previous is None or _alias_preference(alias.name) > _alias_preference(previous):
                    found[local] = alias.name
    return found


def _keep_shadowed_aliases(aliases: dict[str, str], shadowed: set[str]) -> dict[str, str]:
    """Drop the aliases `shadowed` rebinds — EXCEPT the clause builders (`#12020` round 7).

    ⛔ ⛔ THIS IS NOT `_accepted_homes`' PARTITION, and saying it was cost a review round (round 7
    P3). `_accepted_homes` splits on the LEVEL axis (`SEAM_CALL` vs "bare home is enough", which
    admits both builders AND `UNGATED_CALLS`); this splits on the CREDIT axis, and the two groupings
    are different. There are THREE buckets here, not two:

    * `SEAM_CALL` — DROP. Dropping leaves the writer a function that reaches nothing, so it cannot be
      `gated`; keeping a shadowed one can make it `gated`, which is OUTSIDE `NEEDS_A_DECLARATION` —
      an over-credit that HIDES it (`#12020` round 3, measured: a writer-local `_enc = lambda p: p`
      still credited `encode_for_row`).
    * `UNGATED_CALLS` (`encode_for_store`, `compute_session_embedding`) — DROP, but not for the
      reason `SEAM_CALL` is dropped, and the outcome is not always `unresolved_write` (round 7 P3,
      measured): a shadowed ungated alias leaves the writer `unresolved_write` when it has its OWN
      write clause (it owes a declaration) and leaves it `{}` — ABSENT — when it has none, where
      keeping the alias yields `producer`. The entry lost in that second case is a `producer`, which
      owes no declaration, so the drop is still the safe side; `_ALIAS_HOMES`' "dropping a doubtful
      alias makes the writer INVISIBLE (measured `{}`) … over-credit is the safe direction" note
      speaks about the LEVEL rule, not about this one, and the two are not interchangeable.
    * `WRITE_CLAUSE_BUILDERS` — KEEP. Dropping is the DANGEROUS direction: `_EMBED_WRITE` cannot see
      `SET y += $p`, so the alias is the ONLY discovery signal, and dropping it does not demote the
      writer, it DELETES it (measured `{}` for three idiomatic module-level rebindings that still
      reach the builder: a `try/except ImportError` fallback, a `functools.partial` wrapper, and an
      `if False:` assignment).

    ⛔ What builder over-credit COSTS, stated as measured rather than as a bound (`#12020` round 7 P3):
    it either ADDS a writer that owes a declaration, or — when the kept alias was genuinely rebound
    to a non-builder — RECLASSIFIES an existing `producer` as `ungated`, imposing a declaration on a
    writer that stores nothing (`_writes_an_embedding` is satisfied by the kept `_set(…)` call;
    measured `ungated` where the blanket drop yields `producer`). Both outcomes stay INSIDE
    `NEEDS_A_DECLARATION`, so the arm is fail-closed; the second is the "false declaration" direction
    — the cost `WRITE_CLAUSE_BUILDERS`' own residual already names — and it has no live instance
    (measured: the 32-entry population and its kinds are identical under this helper and the blanket
    drop).

    ⛔ The shadow set is scope-wide ON PURPOSE (a rebinding anywhere in the module makes a bare
    name ambiguous for a GATE spelling); the builder arm is the one place where that ambiguity costs
    more than it buys.
    """
    return {k: v for k, v in aliases.items()
            if v in WRITE_CLAUSE_BUILDERS or k not in shadowed}


def _locally_bound(node) -> set[str]:
    """Names ``node`` (a writer definition) binds in ITS OWN SCOPE — shadowed import aliases.

    Any binding in the writer's own scope counts — assignment, annotated/augmented assignment,
    `for`/`with`/`except` target, a nested `def`/`class` NAME (the name binds here; its body is a
    different scope), a parameter, a walrus. The question is only "does this name, inside this
    writer, still mean the imported object?", and there is NO single safe answer. `_keep_shadowed_aliases`
    holds it, and that split is NOT `_accepted_homes`' (round 7 review P3 retracted exactly that
    equation; round 8 P3 found it still here — `_accepted_homes` groups the builders WITH
    `UNGATED_CALLS`, while this groups them apart):

    * `SEAM_CALL` — dropping is right: keeping a shadowed one can class the writer `gated`, which is
      outside `NEEDS_A_DECLARATION` (`#12020` round 3, measured: a writer-local `_enc = lambda p: p`
      still credited `encode_for_row`).
    * `UNGATED_CALLS` — dropping is right, and the outcome is NOT always `unresolved_write`: with an
      own write clause the writer lands there and owes a declaration; WITHOUT one it is absent (`{}`),
      where keeping the alias yields `producer` — an entry that owes nothing (round 7 P3, measured).
    * `WRITE_CLAUSE_BUILDERS` — KEEPING is right: the alias is the only discovery signal, so dropping
      it does not demote the writer, it deletes it.

    This function only answers "which names does this scope bind"; the builder arm skips the DELETION,
    never the question.

    ⛔ OWN SCOPE ONLY, and that is not symmetry with the module pass — it is a measured fail-open
    (`#12020` round 5). `ast.walk(node)` descends into a NESTED `def`, so a nested function's
    PARAMETER dropped the writer's module alias. For a `SEAM_CALL`/`UNGATED_CALLS` alias that only
    demotes the writer; for a CLAUSE-BUILDER alias the alias IS the only discovery signal
    (`_EMBED_WRITE` cannot see `SET n += $p`), so the writer vanished from the population entirely:

        from tortoise.vector_write import set_embedding_clause as _set
        def outer(proj):
            def helper(_set):            # binds only inside `helper`
                return _set
            return proj.g.query("MATCH (y) SET y += $p", {"p": _set("y")})
            → discovered NOTHING before this fix; `unresolved_write` without the nested def.

    Pinned by `ALIASED_IMPORT_SHAPES`' `nested_scope_parameter_does_not_shadow` arm.

    ⛔ `ast.alias` is NOT counted as a shadow by itself: the import is what CREATES the alias, and
    counting every one would drop the honest `function_level_alias` shape, whose whole point is that
    the writer's own scope binds it. An import that binds the name to something ELSE is a different
    fact and IS counted (`_imports_that_REBIND`, `#12020` round 6 review P2). `MatchAs` /
    `MatchStar` / `MatchMapping.rest` and a WALRUS inside a comprehension bind in THIS scope too,
    and each of them was measured `gated` (owed nothing) before `_own_scope_bindings` knew them.
    """
    return _own_scope_bindings(node)


def _seam_module_calls(node, aliases: dict[str, str]) -> set[str]:
    """The gate seam reached through the :data:`SEAM_MODULE` module (#13447).

    Returns the matched call names (empty when the writer does not reach it).

    ⛔ THE RECEIVER IS DECIDED BY ITS BINDING, NEVER BY ITS SPELLING (`#13447` review cycle 7, P2).
    The question is *"does this name still mean the module?"*, which is the same question
    `_locally_bound` / `_keep_shadowed_aliases` already answer for every other seam spelling in
    this file — and the answer has to come from the import map, not from what the identifier looks
    like. A name that merely READS like the module is not the module:

        from tortoise import derived_embedding      # ← the module: a reach
        def w(derived_embedding): …                 # ← a PARAMETER: not a reach
        def w():
            _derived_embedding = make()             # ← an ASSIGNMENT: not a reach
        from other.pkg import derived_embedding     # ← a FOREIGN import: not a reach

    Crediting any of the last three classes the writer `gated`, which is OUTSIDE
    `NEEDS_A_DECLARATION` — so it stops owing a declaration while never reaching the gate. That is
    `#12020` round 3's failure class (a writer-local `_enc = lambda p: p` still credited
    encode_for_row`), re-created one seam over, and it is the direction this module exists to close.

    Two conditions, both required:

    * the receiver RESOLVES through the writer's own import map (`aliases`) to :data:`SEAM_MODULE`;
      `SEAM_MODULE` is enrolled in `_ALIASABLE_CALL_NAMES` / `_ALIAS_HOMES` so `_import_aliases`
      resolves `from tortoise import derived_embedding` and `from . import derived_embedding`
      unchanged, and `_imports_that_REBIND` counts a foreign import as the rebinding it is;
    * the receiver is NOT bound where the call sits — belt AND braces, because the caller already
      drops shadowed aliases through `_keep_shadowed_aliases` and this function is also called
      directly (its unit test, and any future caller) with a hand-fed map. That second half is
      PINNED, not assumed: the DIRECT-CALL arm of
      `tests/test_dod_5090_probe.py::test_a_receiver_that_only_CONTAINS_the_seam_name_is_not_a_reach`
      hands this function an alias map that still RESOLVES the receiver while the node's own `def`
      binds it, which is the one shape this check can save (`#13447` review cycle 8, P3 — the
      mutant that deleted it survived every other row in the file).

    ⛔ "where the call sits" — NOT "in the writer's own scope" (`#13447` review cycle 10, P2,
    measured). This walk descends the whole subtree, so a nested `def`'s PARAMETER bound only
    inside it, and reading the writer's own scope once left the same rebinding forgiven one scope
    down: a writer with `def helper(derived_embedding): return derived_embedding.encode('x')` and
    an own ungated write clause measured `gated` — outside `NEEDS_A_DECLARATION`, i.e. owing no
    declaration while never reaching the gate. The shadow is therefore threaded DOWNWARD per scope
    (the shape `_named_callees` already uses, and for the same reason: "own scope only" would drop
    the legitimate closure). Pinned — in both directions — by
    `tests/test_dod_5090_probe.py::test_a_receiver_REBOUND_in_the_writers_scope_is_not_a_reach`'s
    nested rows.

    An UNRESOLVED receiver — including the shape no rule in this file resolves
    (`import tortoise.derived_embedding as de`, an `ast.Import`, which `_import_aliases` does not
    read) — is reported the pre-#13447 way (`unresolved_write`, i.e. it owes a declaration). That is
    the false-BLOCK direction, chosen deliberately: the other one makes the census blind to a gate
    reach (`#12020`).

    ⛔ The SPELLING arms are gone rather than narrowed a second time. Containment
    (`SEAM_MODULE in name`) credited `derived_embedding_client.encode(...)` — a different object
    with the same attribute, i.e. exactly the reach this docstring says does not count (`#13447`
    review cycle 3, issue 7). Its replacement, a `"_" + SEAM_MODULE` SUFFIX, credited every
    `*_derived_embedding` receiver (`my_derived_embedding`, `#13447` review cycle 6, issue 1). Both
    were re-spellings of the same unasked question, which is why cycle 7 replaced the question
    (binding) instead of the answer (a third spelling). Pinned by
    `tests/test_dod_5090_probe.py::test_a_receiver_that_only_CONTAINS_the_seam_name_is_not_a_reach`
    (the substring/suffix rows) and
    `…::test_a_receiver_REBOUND_in_the_writers_scope_is_not_a_reach` (the three binding rows).
    """
    import ast

    out: set[str] = set()

    def visit(current: ast.AST, shadowed: frozenset[str]) -> None:
        """Walk the subtree, adding each NESTED scope's own bindings for ITS subtree only.

        ⛔ The shadow is threaded DOWNWARD, never read as "own scope only" (`#13447` review cycle
        10, P2 — measured): the previous body asked `_locally_bound(node)` ONCE and then walked
        with `ast.walk(node)`, which descends into nested `def`/`lambda` bodies, so the SAME
        rebinding this file reds one scope up was silently forgiven one scope down —

            def _w(proj):
                def helper(derived_embedding):     # binds in `helper` only
                    return derived_embedding.encode('x')
                return proj.g.query('MATCH (n:Point) SET n.embedding = $e', …)

        measured `('gated', 'encode_for_row')`, i.e. outside `NEEDS_A_DECLARATION`: the writer
        stopped owing a declaration while never reaching the gate. `_named_callees` already
        threads its shadow the same way, and its docstring states the reason ("the fix is NOT
        'own scope only'" — that would drop the legitimate closure).
        """
        if isinstance(current, _NEW_SCOPE_NODES):
            # Includes the ROOT when it is itself a writer `def`, so the seeding below is not the
            # only path — and it is idempotent, because the two sets are the same question.
            shadowed = shadowed | frozenset(_own_scope_bindings(current))
        if isinstance(current, ast.Call):
            func = current.func
            if isinstance(func, ast.Attribute) and func.attr in SEAM_MODULE_CALLS:
                name = getattr(func.value, "id", None)
                if name is not None and name not in shadowed:
                    # ⛔ `aliases.get(name)` with NO bare-name fallback: `aliases.get(name, name)`
                    # made the resolution a no-op, so this guard could never fire for a name the
                    # writer never imported — the only case that matters (`#13447` cycle 7, P2).
                    canonical = aliases.get(name)
                    if canonical is not None and canonical.split(".")[-1] == SEAM_MODULE:
                        out.add(func.attr)
        for child in ast.iter_child_nodes(current):
            visit(child, shadowed)

    visit(node, frozenset(_own_scope_bindings(node)))
    return out


def _named_callees(node) -> set[str]:
    """Calls whose func is a BARE `Name` — the only shape an import alias can bind.

    ⛔ `_callees` also answers a `func.attr`, which is right for matching a literal spelling but
    wrong for resolving an alias: `client._enc(x)` is a different function on a foreign object, and
    resolving it through the import map credited it as the gate seam (#12020 round 3, measured:
    `unresolved_write` -> `gated`, i.e. the writer stopped owing a declaration).

    ⛔ A bare `Name` is not enough on its own (`#12020` round 7 review, P2 — measured): the shadow
    set (`_locally_bound`) is deliberately OWN-SCOPE-ONLY, while this walk descends the WHOLE
    subtree, so a nested scope's PARAMETER was attributed to the writer:

        from tortoise.embeddings import encode_for_row as _enc
        def w(proj, text):
            def helper(_enc):          # binds in `helper` only — the writer keeps the module alias
                return _enc(text)
            proj.g.query("MATCH (n:Point) SET n.embedding = $e", {"e": "x"})
            return helper(str.upper)

    measured `gated` here and `unresolved_write` on `main` — the same fail-open direction rounds
    3/4/6 closed, one scope down. The lambda spelling `(lambda _enc: _enc(text))(…)` does it too.

    ⛔ The fix is NOT "own scope only": that would drop the legitimate closure
    (`def helper(): return _enc(text)`, where `_enc` really is the module alias, so the writer
    genuinely reaches the gate and `gated` is the right answer). The shadow is threaded DOWNWARD
    per scope instead — a name is dropped only inside the subtree that rebinds it.

    ⛔ THIS SHADOW MODEL GOVERNS THE ALIAS PATH ONLY (measured, `#12020`): the caller credits the
    LITERAL spelling from `_callees`, which this walk does not filter, so a writer that rebinds
    `encode_for_row` in its own scope — or imports that name from a FOREIGN module — still reads
    `gated`. The same two shapes spelled through an alias are `unresolved_write`, which is why the
    asymmetry is not visible from reading this function alone. Named in
    `UNDECIDABLE_WRITE_SHAPES` ("literal seam spelling …"), not resolved here.

    ⚠️ This walk answers SCOPE, and one neighbour of this bug is a REACH question it does not
    answer: a seam call the writer never RUNS — a never-called nested `def`, a never-called
    `lambda` body, a method of a class the writer never instantiates, or a call behind an
    `if False` / after `return` in the writer's OWN scope — is still credited to the writer, so
    it reads `gated`. ⛔ `gated` does NOT imply it reached nothing: the seam branch pre-empts the
    write predicate, so a writer that ALSO reaches an ungated primitive is masked out of
    `NEEDS_A_DECLARATION` (measured `ungated` → `gated`), and the wanted verdict there is
    `ungated`, not `unresolved_write`. That is NAMED rather than fixed — see
    `UNDECIDABLE_WRITE_SHAPES` ("never-run call"), which the suite pins in both directions.
    """
    import ast

    found: set[str] = set()

    def visit(current: ast.AST, shadowed: frozenset[str]) -> None:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, _NEW_SCOPE_NODES):
                # This subtree's OWN bindings — its parameters, locals, captures, walrus targets
                # and rebinding imports, plus a nested `def`/`class` NAME. ⛔ Threaded DOWNWARD
                # only: the shadow applies INSIDE this subtree, so a legitimate closure that calls
                # the module alias from a nested body keeps its `gated` (see the arm below), while
                # the nested body's own `enc`-named parameter stops crediting the writer.
                # ⛔ What this does NOT fix, and must not be read as fixing: a `global` rebinding
                # inside the nested scope changes the MODULE binding, and this walk is scoped, so
                # the writer's later call is still credited — measured `gated`, and named in
                # `UNDECIDABLE_WRITE_SHAPES` ("`global` rebinding …"). A `nonlocal` against a
                # module-level alias does not even compile, so it is not a shape to claim.
                visit(child, shadowed | frozenset(_own_scope_bindings(child)))
                continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                    and child.func.id not in shadowed):
                found.add(child.func.id)
            visit(child, shadowed)

    visit(node, frozenset())
    return found


def _writes_an_embedding(node, source: str, aliases: dict[str, str] | None = None) -> bool:
    """Whether ``node`` writes a vector — by clause, by clause helper, or into a
    CONTAINER KEY (:data:`_EMBED_CONTAINER_KEY`).

    ``source`` is the function's own text (by line range); the AST pass is what
    sees the container-key shape `_EMBED_WRITE` cannot.
    """
    if _EMBED_WRITE.search(source):
        return True
    # ⛔ `#11274`: a clause builder reached through an IMPORT ALIAS is the same write, and BOTH the
    # text pass above and the container-key pass below are blind to it (the alias renames the call
    # and the clause text lives in the builder).
    aliased_builders = {
        local for local, canonical in (aliases or {}).items()
        if canonical in WRITE_CLAUSE_BUILDERS
    }
    if aliased_builders:
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            # ⛔ A BARE `Name` ONLY — `reader._set("n")` is a foreign object's method that merely
            # shares the alias's spelling, and crediting it reports a writer that owes a
            # declaration and asserts nothing (`#12020` round 5, measured).
            # ⛔ THIS IS ONLY HALF OF `_named_callees`' RULE, and the asymmetry is DELIBERATE
            # (`#12020` round 9 review, measured — the earlier comment here claimed the two rules
            # were the same, which was a claim wider than the code and is corrected rather than
            # implemented). `_named_callees` also threads a per-scope SHADOW downward; doing that
            # here was tried and it is the DANGEROUS direction for a clause builder:
            #
            #     from tortoise.vector_write import set_embedding_clause as _set
            #     def w(proj):
            #         def apply(_set, name):     # binds the name, but the CALLER passes the alias
            #             return _set(name)
            #         return proj.g.query("MATCH (y) SET y += $p", {"p": apply(_set, "y")})
            #
            # `_EMBED_WRITE` cannot see `SET y += $p`, so this call is the writer's ONLY discovery
            # signal. Measured: the shadow-threaded arm DELETES `w` from the population (`apply` is
            # credited, `w` is absent) where the arm below credits it — and a deleted writer owes no
            # declaration at all, which is the direction `#11274` exists to close and the one
            # `_keep_shadowed_aliases` states as "does not demote the writer, it DELETES it".
            # ⛔ So the residual is the MIRROR one and it is NAMED, not hidden: a builder-named call
            # inside a nested scope that binds the name is credited to the ENCLOSING writer even when
            # the nested body never receives the alias (`def helper(_set): return _set("y")`). That
            # over-credits a declaration nobody can write — cry-wolf — and is the lesser of the two.
            # Pinned both ways in `ALIASED_IMPORT_SHAPES`:
            # `builder_alias_inside_a_SHADOWING_nested_scope` and — the row that reds if this arm is
            # ever made shadow-aware — `builder_alias_PASSED_INTO_a_shadowing_nested_scope`.
            if not isinstance(func, ast.Name):
                continue
            if func.id in aliased_builders:
                return True
    for sub in ast.walk(node):
        if isinstance(sub, ast.Assign):
            targets = sub.targets
        elif isinstance(sub, (ast.AugAssign, ast.AnnAssign)):
            targets = [sub.target]
        else:
            continue
        for target in targets:
            for part in ast.walk(target):
                if (
                    isinstance(part, ast.Subscript)
                    and isinstance(part.slice, ast.Constant)
                    and part.slice.value == _EMBED_CONTAINER_KEY
                ):
                    return True
    return False

#: ── The RESOLVED census (#10541) ────────────────────────────────────────────
#: A three-name callee vocabulary cannot tell a legitimate exemption from a
#: bypass, so bullet 2 used to be held at `PARTIAL` over every function the
#: instrument could not resolve. Each such function is now carried by ONE of
#: the classes #10541 names, with the `path::symbol` that decides it. The entries
#: below were READ at their seam — not inferred from a name.
#:
#: ⛔ `path:LINE` IS NOT EVIDENCE, and this table learned that the expensive way:
#: the first version cited offsets, `sdk.py` then grew ~43 lines on `main`, and
#: every `tortoise.sdk::*` citation in it pointed at unrelated code — while
#: `#5090`/`#10541` quote this census as the justification for the classes
#: (review round 17, P3). Nothing executed the offsets (`_census_class` reads
#: `entry[0]` only), so they rotted silently. A SYMBOL is stable under an
#: unrelated edit and still fails when the seam leaves the function the entry
#: names; `CENSUS_EVIDENCE` carries one `(path, symbol, needle)` citation per
#: entry and `census_evidence_violations()` re-derives all of them, so the next
#: drift is a RED test rather than a claim nobody can check.
#:
#: ⚠️ `recognised_producer` here means "DIRECTLY reaches a recognised producer"
#: — the canonical clause builder (`set_embedding_clause`,
#: tortoise/vector_write.py) or the session producer (`_session_embedding` →
#: `compute_session_embedding`). It does NOT mean `encode_for_row`: NONE of the
#: six calls it, so under #10541's literal class-1 wording ("route it through
#: `encode_for_row`") none of them is a CONVERSION.
#: Why each of the six is nonetheless legitimate is stated PER ENTRY, not as a
#: blanket: the declaration #5008 owns covers the session chain
#: (`_session_event_write`, `ingest_corpus`, `_embedding_repair_attempt`) and
#: nothing else. The other three (`restore_graph`, `_event_plain_merge`,
#: `_rebuild_all_replay`) carried NO declared exemption in the PRODUCT until
#: `#11085` — they store a vector computed or backed up UPSTREAM, through the
#: canonical builder, and that reading now has a runtime home in
#: `tortoise/embed_writer_register.py` (`#11085` owns those three declarations).
#: ⛔ This census is a READ-ONLY INSTRUMENT and licenses nothing: the product
#: declaration, not this table, is what an exemption is ALLOWED to point at.
#: From `#11444` row 1 READS that declaration (`declared_writers()`), and this
#: census stays what it always was — the over-inclusive MEASUREMENT the register
#: classifies. The two are not one population and neither replaces the other.
#: The name also inverts this file's own `kind == "producer"`, which means
#: "computes a vector another function writes"; that is a wart, kept because
#: #10541 names the class.
#: `exempt` — the function is not a producer of a STORED vector: it renders the
#:   clause, forwards one, journals one, reads one, sets a FLAG or emits a
#:   DIAGNOSTIC, or merely MENTIONS one in a comment/docstring (the instrument's
#:   own false positives), or stores one under a NAMED owner exemption.
#: `bypass` — a write that escapes the rule. Measured: **none**.
CENSUS_RECOGNISED = "recognised_producer"
CENSUS_EXEMPT = "exempt"
CENSUS_BYPASS = "bypass"
CENSUS_CLASSES = (CENSUS_RECOGNISED, CENSUS_EXEMPT, CENSUS_BYPASS)

WRITER_CENSUS: dict[str, tuple[str, str]] = {
    "tortoise.api::add_point": (
        CENSUS_EXEMPT,
        "`tortoise/api.py::add_point` — discovered by the CONTAINER-KEY shape "
        "(`p[\"embedding\"] = fields[\"embedding\"]`, `_EMBED_WRITE` cannot see it; "
        "`#11274`). It writes a CALLER-supplied vector OVER the server one into the "
        "journal payload, and that is the `#5004` contract rather than a producer: "
        "the key stays PRESENT so an explicit `None` means \"this id has no "
        "vector\", and a foreign vector is CARRIED (restored verbatim on replay) "
        "with NO attestation, because its origin is not ours to vouch for. The "
        "server vector is stamped by `_point` (a different function, under its own "
        "seam). ⛔ A caller-supplied `embedding` is NOT refused by the SDK: `create_point`/"
        "`update_point` store one VERBATIM by a recorded decision (PR `#3018` review P2), so a "
        "TENANT can supply one on those paths — but not through THIS function. Here the branch "
        "guards a vector a DIRECT `EventAPI` caller hands to `add_point(fields=…)` "
        "(`tests/test_write_path_unreachable_seam_5148.py` pins that the key is CARRIED — under "
        "its unimportable seam it cannot tell this branch from `p.update(fields)`); the tenant "
        "doors' journal half lives in `tortoise.sdk` "
        "(`_journal_snapshot_from_create_map` → `_emit_event`'s "
        "`clean.setdefault(\"embedding\", None)`, and `update_point`'s `emit_props` on the "
        "`PointRevised` record). Their gate-side half is `gated` and lies outside this "
        "census's population"),
    "tortoise.api::_emit": (
        CENSUS_EXEMPT,
        "`tortoise/api.py::_emit` — a CARRIER: the vector its record carries is stamped by the "
        "seam (`stamp_journal_embedding`) and stored by the FOLD, so there is no store clause in "
        "its own body (`NO_LIVE_VECTOR` in `tortoise/embed_writer_register`). The instrument's "
        "match is COMMENT PROSE — `#12000`'s F1b note quotes the shape its guard REJECTS "
        "(a non-numeric `embedding` on the keyword payload), and `_EMBED_WRITE` reads raw "
        "source, so a comment naming the rejected shape enrols the function. The same "
        "prose-match class as `tortoise.sdk::_update_entity` and "
        "`tortoise.projection::_prewipe_synthetic_write_scope`"),
    "tortoise.api::_verify_record_vector_width": (
        CENSUS_EXEMPT,
        "`tortoise/api.py::_verify_record_vector_width` — a VERIFIER, not a producer: it reads "
        "the record's declared `embedding_width` and the width's own vector and asks the seam "
        "whether the declaration is truthful (`#11835` review round 9, P1). ⛔ IT DOES CONTAIN ONE "
        "WRITE — the `#11996` round-14 materialisation writes an envelope-carried one-shot "
        "iterable back into the journal payload (`payload[\"embedding\"] = seam_values`, "
        "inside `_verify_record_vector_width` itself), which is the CONTAINER-KEY shape "
        "`#11274` widened this instrument for. "
        "That write lands in no graph and names no label, so `NO_LIVE_VECTOR` still holds; the "
        "earlier wording (\"its matches are its PROSE … issues no write at all\") is now false "
        "and is corrected here rather than left to mislead the next reader. The OTHER matches "
        "are prose — the DOCSTRING reproducing the measured `_emit(...)` calls and the body "
        "comments recording later measured cases — because `_EMBED_WRITE` reads raw source, as "
        "it does for `tortoise.projection::_prewipe_synthetic_write_scope`'s"),
    # ⛔ ONE entry per name: a second literal key for the same name SILENTLY OVERRIDES the
    # first (Python's last-wins dict semantics — the LATER row wins and the earlier one is
    # dead; an active override, not a harmless no-op). `ruff`'s F601 is the only LINTER that
    # catches it, and it caught this one only post-merge on `main` — the pytest lane could
    # not, until `#9314`'s pin
    # (`tests/test_dod_5090_probe.py::test_the_census_has_no_DUPLICATE_dict_key_in_its_source`).
    # ⛔ That pin exists TWICE this merge: `main`'s `#9314` version and #12182's review cycle-7 P2
    # version are the same detector written independently, and this rebase keeps ONE of them — the
    # `#12182` one, which also covers `WRITER_LABEL_OVERRIDES` and asserts each literal's key count
    # still equals its runtime dict's. Only the NAME changed here; re-derive the pin, never cite the
    # deleted name. ⛔ And do not RE-WIDEN that pin's source scan to `ast.walk`: the three tables are
    # module-level declarations, so the top level is the only scope where "the table" is a single
    # object. (This is not a duplicate fail-open fix — the duplicate assert fires per visited node,
    # so a decoy cannot hide one. What a decoy CAN shadow is the trailing checks that read `seen`:
    # the runtime-dict key count and the per-literal key floors, plus the vacuity set when the decoy
    # names a table absent at top level. Re-measured: a real duplicate plus a 23-key decoy still
    # reds.)
    # Provenance and the carrier rationale are merged into this row so neither reading is lost.
    # `#12948`: the public `create_source` was RETIRED into the SOURCES/MINE/SESSION
    # containers, so the BODY (and therefore this census row) now lives at the private
    # `_create_source`. The key follows the symbol the instrument finds: the retired
    # public alias is no longer a writer, and a row keyed on it would be a declaration
    # of nothing.
    "tortoise.sdk::_create_source": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_create_source` — the instrument's ONE match is a REFUSAL MESSAGE, "
        "not a store: the `#11858` marker family's error string says \u201cpass `embedding=` and it "
        "declares the truth\u201d, and `_EMBED_WRITE` reads raw SOURCE, so quoting the rejected "
        "keyword enrols the function — the same PROSE class as `tortoise.api::_emit` and "
        "`tortoise.api::_verify_record_vector_width`. That match is an OPERATOR-FACING REFUSAL, "
        "and the only `embedding=` in the body is that guard's own `ValueError`: it refuses a "
        "caller-supplied MARKER over the ASSEMBLED `ev` **before** the props write (measured at "
        "`tortoise/sdk.py`'s `_caller_markers` raise, above the money gate and this door's "
        "`props` write), so the exemption rests on a guard ORDERED AHEAD of what it protects — "
        "not on the absence of a write. ⛔ What was measured is the ABSENCE OF A "
        "CYPHER LITERAL IN THIS FUNCTION'S OWN SOURCE: zero `.query(`, no `SET `, in 35,275 "
        "CHARACTERS (35,541 bytes at the `#12182` head it was measured on; the SAME BODY "
        "re-measures 35,672 characters / 35,940 bytes / 141 non-ASCII at the `#12948` head, the "
        "delta being growth since that reading — the function carries non-ASCII characters, so the character "
        "count and the byte count differ and the figure must say which); its `MERGE`/`CREATE` "
        "spellings are ALL prose — docstring and `#` comments, none in executable code. The "
        "COUNT, with its tokenisation named because that is what two readers disagreed about "
        "(`#12182` cycles 7-8): 8 word-boundary spellings — 3 in the docstring, 5 in `#` "
        "comments — plus 2 forms that are not the keyword (`re-MERGEs`, `MERGEs`), which is why "
        "an unanchored substring count reads 10. Both figures reproduce; only the anchored one is "
        "the published split, so say which when quoting it. ⛔ And the door's own write path "
        "issues NO CLAUSE OF ITS OWN — but it DOES PERSIST THE CALLER'S VECTOR, which an earlier "
        "revision of this row denied (`#12182` cycle 9, P1, corrected). The old measurement was taken "
        "on the STATIC clause text and is true only there: it delegates the `:Source` MERGE to "
        "`self._create_entity` (`tortoise.sdk::_create_entity` — a SYMBOL, not a "
        "`path:LINE`, which this table bans because an offset rots silently), which funnels "
        "to `tortoise.projection.entities::_upsert_source`, whose `SET` "
        "lists carry no vector property and whose one occurrence of `embedding` is the comment "
        "“Identity is a canonicalised URL — NEVER an embedding (STORAGE §9.4)” — but which ends by "
        "funnelling extra props through `_persist_extra_props(..., allow_keys=_allow)`, "
        "where `_allow = self._SOURCE_EXTRA_PROPS` and is widened ONLY under `_stub_completion` by "
        "`_SOURCE_CAPTURE_REPLAY_PROPS` (`sessionId`/`capturedAt`/`eventId`) — so name the SET, not "
        "the bare constant (`#12182` cycle 10, P3); that closed surface DECLARES `embedding` and "
        "emits `SET n += $extra`. Measured live: "
        "`create_source(url, kind, props={'embedding': [0.1, 0.2, 0.3]})` then "
        "`MATCH (s:Source {url:$u}) RETURN s.embedding` returns the caller's array, and a no-props "
        "control node has no such key. ⛔ So `#12180`'s PREMISE IS CORRECT (a caller vector lands on "
        "`:Source` with no gate and no width check) and this row does NOT close it. That is the "
        "`#5004` caller-vector contract, which arrived on `main` in `18d43e0462` (`#12113`); the "
        "disposition is the one `tortoise.api::add_point` carries — exempt as a CARRIER, and "
        "`tortoise/projection/entities.py::_upsert_source`'s passthrough legitimately stores "
        "`s.embedding` for the vector retrieval leg to read — NOT because no store is reachable "
        "through it. ⛔ A `:Source` "
        "vector ALSO exists — `_upsert_document` writes one via `set_embedding_clause(\"s\")` on the "
        "document path — so `no-live-vector` here is a claim about this body, not about the label "
        "(`#12182` review cycle 3, P3). Added by `#12113` and landed on `main` undeclared; `#12180` "
        "owns that finding, and the probe was RED on `main` before this branch touched it "
        "(measured: 5 failures whose only unclassified name is this one). `NO_LIVE_VECTOR` in "
        "`tortoise/embed_writer_register` STILL HOLDS for this body — the door issues no clause "
        "of its own and carries no label; it is the caller's vector, persisted by "
        "`_upsert_source`'s passthrough, that the retrieval leg reads. \u26d4 Its guard is no longer RED: the register REFUSES a "
        "duplicate declaration of this key at import (`#12182` review cycles 6/9). \u26d4 COUNT the "
        "declarations, do not assume an ordinal or a per-table shape: `#12016` added one in EACH dict "
        "and `#11996` another in EACH (two additions per commit), and at `11e733f938` the key sat TWICE "
        "INSIDE EACH OF THE TWO DICTS — `WRITER_CENSUS` (24 keys, 2 of them this one) and "
        "`CENSUS_EVIDENCE` (25 keys, 2 of them this one) — i.e. FOUR declarations in the file and TWO "
        "in any ONE dict, which is the last-wins shape this row warns about. No table ever held "
        "THREE. (Re-counted in `#12182` cycle 10 by AST over every commit that touched this file; "
        "`main`'s `f33f5e2c32` says the same — `WRITER_CENSUS` and `CENSUS_EVIDENCE` EACH carried the "
        "key twice.) The reading this row carried was WRONG — \"a second … a third\" — and so was the "
        "per-dict appositive written into the REGISTER's sentence mid-review, \"one per dict\": at "
        "`11e733f938` the CENSUS dicts EACH "
        "held the key TWICE, not once. \u26d4 The REGISTER's ordinal is NOT thereby wrong, and an earlier "
        "revision of this sentence said it was: `_DECLARATIONS` is ONE table and held the key 1\u00d7 after "
        "`#12016` and 2\u00d7 after `#11996`, so \"the FIRST … a SECOND\" measures TRUE there (`#12182` "
        "cycle 11). Only its per-dict appositive was false, because it described the CENSUS population "
        "while naming a register count. Two tables, two counts — do not carry one onto the other. "
        "This is the surviving census row — surviving a "
        "de-duplication, not a refutation",
    ),
    "tortoise.api::_int_is_float_exact": (
        CENSUS_EXEMPT,
        "`tortoise/api.py::_int_is_float_exact` — a pure PREDICATE (`float(value) == value`, "
        "`#11996` review round 12), not a producer: it reads one `int` and returns a `bool`, "
        "and issues no write of any kind (`NO_LIVE_VECTOR` in "
        "`tortoise/embed_writer_register`). The instrument's only match is its DOCSTRING, "
        "which QUOTES the measured refusal it exists to explain — `embedding=[2 ** 2000]` "
        "under `f32` — and `_EMBED_WRITE` reads raw source, so prose reproducing the shape "
        "matches, exactly as it does for `_verify_record_vector_width` above. ⛔ Not reworded "
        "away: the instrument is deliberately over-inclusive (a bypass that reads as exempt "
        "is the failure its population exists to prevent), so a prose match is READ and "
        "CLASSIFIED here rather than silenced by editing the evidence out of the docstring"),
    "tortoise.consistency::_compare_views": (
        CENSUS_EXEMPT,
        "issues no write; the only WRITE-SHAPED text is a COMMENT in "
        "`tortoise/consistency.py::_compare_views` quoting what `replay(journal)` "
        "cannot produce (`n.embedding=vecf32($embedding)`). The function reads "
        "`\"embedding\"` off both sides and APPENDS it to a divergence field "
        "list — reads and appends, never a write clause"),
    "tortoise.consistency::_graph_fingerprint": (
        CENSUS_EXEMPT,
        "`tortoise/consistency.py::_graph_fingerprint` — discovered by the "
        "CONTAINER-KEY shape (`view[\"embedding\"] = props[\"embedding\"]`, "
        "`#11274`). It copies a vector READ OFF THE GRAPH (`props` comes from "
        "`graph_view`) into a comparison view dict, so the write target is an "
        "in-memory view and not a stored vector — a READ, the same direction as "
        "`turn_prior_vectors`"),
    "tortoise.hosted_backup::restore_graph": (
        CENSUS_RECOGNISED,
        "`tortoise/hosted_backup.py::restore_graph` writes through the canonical "
        "clause builder (`set_embedding_clause(\"n\", \"r.v\")`) from the "
        "backed-up row"),
    "tortoise.projection.entities::_event_plain_merge": (
        CENSUS_RECOGNISED,
        "`tortoise/projection/entities.py::_event_plain_merge` — "
        "`set_embedding_clause(\"e\", preserve_on_null=False)` / "
        "`set_embedding_clause(\"e\")`, the canonical clause"),
    "tortoise.projection::_apply_one": (
        CENSUS_EXEMPT,
        "`tortoise/projection/__init__.py::_apply_one` — the instrument's match "
        "is COMMENT PROSE, and the class is not inferred from that: the fold "
        "never writes the vector, which the same comment states in its own "
        "words (`⛔ This fold never SETS a real value`). `#8488`/`#10523` "
        "documented the caller-vector clear as `#   2. a CALLER-VECTOR write "
        "(`embedding=[…]` / `embedding=None`)`, and that prose is what "
        "`_EMBED_WRITE` matches; the vector write belongs to the CARRIER "
        "(`_upsert_point_props`, `n.embeddingText=$et`), not to this replay. "
        "The only property the function touches is the TEXT prop — "
        "`p.pop(\"embeddingText\", None)` — on an in-memory `{id: point}` "
        "dict. Exempt as a fold of state computed ELSEWHERE, the same "
        "direction as `turn_prior_vectors` (a mirror), and NOT the map-merge "
        "the `_update_entity` entry carries: there is no `SET n += $p` here"
    ),
    "tortoise.projection::_prewipe_synthetic_write_scope": (
        CENSUS_EXEMPT,
        "`tortoise/projection/__init__.py::_prewipe_synthetic_write_scope` — the "
        "match is inside the scope's DOCSTRING and the statement NULLs the "
        "vector (`SET n.embedding = NULL`); a wipe is not a producer"),
    "tortoise.projection::_rebuild_all_replay": (
        CENSUS_RECOGNISED,
        "`tortoise/projection/__init__.py::_rebuild_all_replay` calls "
        "`set_embedding_clause(\"n\", \"$emb\")` (canonical clause). Its labels "
        "are LITERAL (`n:Point` in that function's own Cypher) — the label reads "
        "UNKNOWN only because the `unresolved_write` branch hardcodes "
        "`UNKNOWN(unresolved producer)` and never derives one. ⚠️ It also holds "
        "two OTHER embedding statements this class does not rest on: "
        "`SET n.embedding = NULL` (a wipe) and a DIRECT `n.embedding = $emb` "
        "that bypasses the canonical builder"),
    "tortoise.record_read::turn_prior_vectors": (
        CENSUS_EXEMPT,
        "`tortoise/record_read.py::turn_prior_vectors` — `embedding=row[2]` "
        "populates a dataclass from a returned row: a READ, with no write clause"),
    "tortoise.sdk::_embedding_repair_attempt": (
        CENSUS_RECOGNISED,
        "the repair helper DOES compute and store: "
        "`tortoise/sdk.py::_embedding_repair_attempt` carries "
        "`embedding = self._session_embedding(...)` and `set_embedding_clause(\"e\")` "
        "in its own body. It is a producer on the #5008 session chain, and a "
        "repair by ROLE — both, so `exempt` would contradict the classes above"),
    "tortoise.sdk::_event_raw_write_door": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_event_raw_write_door` — a TRANSPORT door: it forwards "
        "an already-computed `embedding` into `query_params` and executes the "
        "statement inside `_live_write_scope` (the §17.1 sanctioned live-write "
        "lane); it never computes one"),
    "tortoise.sdk::_index_gate_read": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_index_gate_read` — discovered by the CONTAINER-KEY "
        "shape (`g[\"embedding\"] = rows[0][0]`, `#11274`). It is the fast-path "
        "ROUTER READ: every statement it issues is a `MATCH … RETURN`, and the "
        "container it fills is its own `g` dict — the vector is read off a "
        "returned row and never written, the `turn_prior_vectors` direction"),
    "tortoise.sdk::_index_process_unit": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_index_process_unit` — the instrument's match is the "
        "DIAGNOSTIC STRING `\"error\": \"indexed with embedding=None \"`, not a "
        "write clause. That line sits on the `merge_outcome == \"indexed\"` "
        "branch of the unit-completion path, whose store is DELEGATED to "
        "`_session_event_write` in the same module. Its other stores are both "
        "DELEGATED to `_embedding_repair_attempt`, at TWO distinct sites: the "
        "repair-only branch (`embedding_only_incomplete`), and the "
        "post-full-write repair site — whose own comment records that the "
        "repair-only branch is NOT re-entered. Every callee is a recognised "
        "producer, so this function produces no vector of its own"),
    "tortoise.sdk::_journal_event_raw_write": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_journal_event_raw_write` — the instrument matches the "
        "SIGNATURE DEFAULT (`embedding=None`), not a write clause: `_EMBED_WRITE` "
        "cannot see the dict-key form `record[\"embedding\"] = embedding` in that "
        "function. It stores no LIVE graph vector, but its journal IS the "
        "sanctioned replay carrier (`_upsert_event` consumes `embedding` off the "
        "record instead of recomputing it) — exempt as a sanctioned carrier, NOT "
        "because no store is reachable through it"),
    "tortoise.sdk::_session_event_write": (
        CENSUS_RECOGNISED,
        "`tortoise/sdk.py::_session_event_write` — `self._session_embedding(...)` "
        "→ `compute_session_embedding` (the documented #5008 exemption) + "
        "`set_embedding_clause`"),
    "tortoise.sdk::_update_entity": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_update_entity` — the instrument's match is a COMMENT, "
        "but that is only what the regex MATCHED — the function DOES store: "
        "`point_props = dict(props)` keeps a caller-supplied `embedding` through "
        "the map-merge (`SET n += $p`). `_EMBED_WRITE` cannot see a map-merge. "
        "Exempt on the NAMED #4094 exemption, not on absence of a write"),
    "tortoise.sdk::_write_capture_turns": (
        CENSUS_EXEMPT,
        "`tortoise/sdk.py::_write_capture_turns` — discovered by the "
        "CONTAINER-KEY shape (`_turn_snapshot[\"embedding\"] = turn_embs[i] …`, "
        "`#11274`). The vector is `turn_embs[i]` (or the already-stored one) and is "
        "never computed here: no `encode_for_row`, no `set_embedding_clause` in the "
        "body. Exempt as the SANCTIONED TURN-RECORD carrier of the `#5008` session "
        "chain — the same direction, and for the same reason, as "
        "`_journal_event_raw_write`: its record IS what the rebuild reads the "
        "vector back from (`#8488`), not a store reached around the gate"),
    "tortoise.sdk::_ingest_corpus": (
        CENSUS_RECOGNISED,
        "`tortoise/sdk.py::_ingest_corpus` — `self._session_embedding(...)` + "
        "`set_embedding_clause(\"e\")`, the same canonical chain"),
    "tortoise.vector_write::set_embedding_clause": (
        CENSUS_EXEMPT,
        "`tortoise/vector_write.py::set_embedding_clause` — the clause BUILDER "
        "itself; it renders the `<alias>.embedding = …` clause and stores no "
        "vector"),
    "tortoise.embed_seam::_external_rows": (
        CENSUS_EXEMPT,
        "`tortoise/embed_seam.py::_external_rows` — a PARSER of an external "
        "provider's answer, discovered because it RETURNS vectors and this census "
        "is over-inclusive at the NAME level by design. Its own body issues no "
        "store and names no graph label: every row it returns goes back to "
        "`ExternalBacking.encode`, and from there to the seam's caller. Arrived on "
        "`main` with `#14220` and no declaration at all — the `#14483` red"),
}


#: `{census key: ((path, symbol, needle), …)}` — every claim above, re-derivable.
#: Each citation names a SYMBOL and a needle that must appear INSIDE that
#: symbol's own source, so:
#:   * an unrelated edit elsewhere in a 47k-line file cannot invalidate it (the
#:     failure the line-number form had), and
#:   * a seam that MOVES out of the function the entry names still reds, which a
#:     bare `path::symbol exists` pin would miss.
#: `census_evidence_violations()` re-derives the lot; the KEY SET must equal the
#: union of `WRITER_CENSUS` and `WRITER_LABEL_OVERRIDES`, so a new entry cannot
#: be added without evidence and evidence cannot outlive its entry.
CENSUS_EVIDENCE: dict[str, tuple[tuple[str, str, str], ...]] = {
    "tortoise.api::add_point": (
        ("tortoise/api.py", "add_point",
         'p["embedding"] = fields["embedding"]'),),
    "tortoise.sdk::_create_source": (
        # ⛔ #11996 landed a DUPLICATE of this same evidence (byte-identical, so it
        # only shadowed) and `ruff check .` F601 caught it on main; its one distinct
        # sentence: deleting the guard (the `raise`) takes the needle AND the
        # population entry away together, so a stale exemption cannot outlive it.
        # Needle 1 is the REFUSAL's own prose — the whole reason this name enrols, and the
        # only `_EMBED_WRITE` match in the body: delete the `raise` and it goes, taking the
        # population entry with it. Needle 2 is the guard's CONDITION
        # (`_caller_markers = sorted(set(ev) & …)`, two lines above the `raise`) and is
        # INDEPENDENT of it — it survives a raise-only deletion, so the two do not travel
        # together. ⛔ Re-derive both rather than assuming: re-deriving is re-deriving the
        # instrument's match, and a stale exemption must not outlive what it exempts.
        ("tortoise/sdk.py", "_create_source",
         "pass `embedding=` and it declares the truth"),
        # …and the guard that makes the class true (it refuses MARKERS; it writes none).
        ("tortoise/sdk.py", "_create_source", "_SERVER_MANAGED_EMBEDDING_MARKERS"),),
    "tortoise.api::_int_is_float_exact": (
        # ⛔ The DOCSTRING's quoted REFUSAL is the entire reason this name is in
        # the population: `_EMBED_WRITE` reads raw SOURCE, so the measured example
        # the predicate's docstring records is what enrolled it. The needle is the
        # refusal's own sentence — reword the example away and the function drops
        # out of the population, which is why this is re-derived rather than
        # assumed (`#11996` review round 17).
        ("tortoise/api.py", "_int_is_float_exact",
         "embedding=[2 ** 2000]` under `f32`"),
        # …and the TOTALITY the row's class rests on: `float()` is undefined above
        # ~1.8e308, so the refusal is a `ValueError` verdict and not a crash.
        ("tortoise/api.py", "_int_is_float_exact", "except OverflowError:"),),
    "tortoise.api::_emit": (
        ("tortoise/api.py", "_emit", 'embedding="abc"'),
        # ⛔ NOT `stamp_journal_embedding =` — that needle matches the import-failure
        # FALLBACK (`stamp_journal_embedding = None`), so it survived deleting the stamp
        # call the row's premise rests on (cycle-3 review, measured). Cite the CALL.
        ("tortoise/api.py", "_emit",
         "event = stamp_journal_embedding(event, creating=False)"),),
    "tortoise.api::_verify_record_vector_width": (
        ("tortoise/api.py", "_verify_record_vector_width",
         "embedding=[0.1234567890123, 1/3]"),
        # ⛔ The DECISION, not the import that feeds it: `JOURNAL_VECTOR_WIDTH_F32 as _F32`
        # survives turning the refusal into an abstention, so it proved less than the
        # row's reason claims (cycle-4 review, measured).
        ("tortoise/api.py", "_verify_record_vector_width",
         "declared != _F32"),
        # ⛔ And the REFUSAL's own sentence, because the decision line above survives turning
        # the refusal into an abstention (`if not truthful: return`) — measured in cycle 5.
        # This needle vanishes under exactly that mutation, which is the drift the row's
        # reason promises against ("a declared f32 over it is refused").
        ("tortoise/api.py", "_verify_record_vector_width",
         "is not what the values say"),),
    "tortoise.consistency::_compare_views": (
        ("tortoise/consistency.py", "_compare_views",
         "n.embedding=vecf32($embedding)"),),
    "tortoise.consistency::_graph_fingerprint": (
        ("tortoise/consistency.py", "_graph_fingerprint",
         'view["embedding"] = props["embedding"]'),),
    "tortoise.hosted_backup::restore_graph": (
        ("tortoise/hosted_backup.py", "restore_graph",
         "set_embedding_clause("),),
    "tortoise.projection.entities::_event_plain_merge": (
        ("tortoise/projection/entities.py", "_event_plain_merge",
         "set_embedding_clause("),),
    "tortoise.projection::_apply_one": (
        ("tortoise/projection/__init__.py", "_apply_one",
         "a CALLER-VECTOR write"),
        ("tortoise/projection/__init__.py", "_apply_one",
         'p.pop("embeddingText", None)'),),
    "tortoise.projection::_prewipe_synthetic_write_scope": (
        ("tortoise/projection/__init__.py", "_prewipe_synthetic_write_scope",
         "SET n.embedding = NULL"),),
    "tortoise.projection::_rebuild_all_replay": (
        ("tortoise/projection/__init__.py", "_rebuild_all_replay",
         "set_embedding_clause("),),
    "tortoise.record_read::turn_prior_vectors": (
        ("tortoise/record_read.py", "turn_prior_vectors",
         "embedding=row[2]"),),
    "tortoise.sdk::_embedding_repair_attempt": (
        ("tortoise/sdk.py", "_embedding_repair_attempt",
         "self._session_embedding("),
        ("tortoise/sdk.py", "_embedding_repair_attempt",
         "set_embedding_clause("),),
    "tortoise.sdk::_event_raw_write_door": (
        ("tortoise/sdk.py", "_event_raw_write_door", "_live_write_scope"),),
    "tortoise.sdk::_index_gate_read": (
        ("tortoise/sdk.py", "_index_gate_read", 'g["embedding"] = rows[0][0]'),),
    "tortoise.sdk::_index_process_unit": (
        ("tortoise/sdk.py", "_index_process_unit",
         "indexed with embedding=None"),),
    "tortoise.sdk::_journal_event_raw_write": (
        ("tortoise/sdk.py", "_journal_event_raw_write",
         'record["embedding"] = embedding'),),
    "tortoise.sdk::_session_event_write": (
        ("tortoise/sdk.py", "_session_event_write",
         "self._session_embedding("),
        ("tortoise/sdk.py", "_session_event_write",
         "set_embedding_clause("),),
    "tortoise.sdk::_update_entity": (
        ("tortoise/sdk.py", "_update_entity", "point_props = dict(props)"),
        ("tortoise/sdk.py", "_update_entity", "SET n +="),),
    "tortoise.sdk::_write_capture_turns": (
        ("tortoise/sdk.py", "_write_capture_turns",
         '_turn_snapshot["embedding"] ='),),
    "tortoise.sdk::_ingest_corpus": (
        ("tortoise/sdk.py", "_ingest_corpus", "self._session_embedding("),
        ("tortoise/sdk.py", "_ingest_corpus", "set_embedding_clause("),),
    "tortoise.vector_write::set_embedding_clause": (
        ("tortoise/vector_write.py", "set_embedding_clause",
         "vecf32({vector_expr})"),),
    # The label OVERRIDE carries evidence too — it is a claim about where the
    # `:Point` write happens, and it drifted the same way (it cited
    # `api.py:318`, which is `vec = encode_for_row(` in a DIFFERENT function).
    "tortoise.api::_point": (
        ("tortoise/api.py", "_point", 'p["embedding"] = vec'),),
    # `#13220` — the override's own evidence: the derivation binds the `embedding`
    # column key on the value the RECORD stores, and that key is the whole claim
    # (there is no Cypher in this module to read, which is why the label needed an
    # override at all). Cited by SYMBOL, never by line: `record_writer.py` is a
    # large module and grows.
    "tortoise.record_writer::derived_embedding_columns": (
        ("tortoise/record_writer.py", "derived_embedding_columns",
         'columns={"embedding": list(vec)}'),),
    # `#13447` — the two seam helpers `WRITER_LABEL_OVERRIDES` names, each cited at the
    # call that makes it a WRITE path for the derivation: `encode` IS the gate reach
    # (it forwards to `embeddings.encode_for_row`), and `fill_missing_row_vectors`
    # reaches it through `derive_row`. Delete either call and the writer leaves the
    # population, taking its override with it — which is why the needle is the call,
    # not an import or a docstring sentence.
    "tortoise.derived_embedding::encode": (
        ("tortoise/derived_embedding.py", "encode",
         "embeddings.encode_for_row(text, width, bounded=bounded, **extra)"),),
    "tortoise.cache_projection::fill_missing_row_vectors": (
        ("tortoise/cache_projection.py", "fill_missing_row_vectors",
         "derived_embedding.derive_row(node.label, props, width=width)"),),
    # `#14483` — the parser's own evidence: every row it returns is normalised by
    # `_external_vector`, so the needle is that CALL. Delete the normalisation (or
    # the parse) and the writer leaves the population, taking this row with it; an
    # unrelated edit elsewhere in `embed_seam.py` cannot invalidate it.
    "tortoise.embed_seam::_external_rows": (
        ("tortoise/embed_seam.py", "_external_rows",
         "rows.append(_external_vector(embedding, index, \"data\"))"),),
    # `#14483` — the two gated writers whose own Cypher names NO label because the
    # store is delegated, so the label is declared in `WRITER_LABEL_OVERRIDES`.
    # Both needles are the call that makes each one a gated WRITE path for the
    # derivation (`derived_embedding.encode`); the label needle proves the label the
    # override names is still the one the body handles.
    "tortoise.sdk::_point_content_revision": (
        ("tortoise/sdk.py", "_point_content_revision",
         "derived_embedding.encode("),
        ("tortoise/sdk.py", "_point_content_revision",
         "MATCH (n:Point {id:$id})"),),
    "tortoise.sdk::create_entity": (
        ("tortoise/sdk.py", "create_entity",
         "derived_embedding.encode("),
        ("tortoise/sdk.py", "create_entity",
         '"ObjectRegistered"'),),
    # `#18012` — the same shape one layer down: the synchronous fallback of the
    # `#17955` deferred record-embedding path reaches the gated seam
    # (`derived_embedding.encode`) and hands the vector to
    # `record_writer::_update_record_embedding`; it issues no store itself, so the
    # needle is the gated CALL that makes it a write path for the derivation.
    "tortoise.record_writer::_deferred_sync_record_vector": (
        ("tortoise/record_writer.py", "_deferred_sync_record_vector",
         "vec = _de.encode("),),
}


def census_evidence_violations(census: dict | None = None,
                              evidence: dict | None = None,
                              root: Path | None = None,
                              overrides: dict | None = None) -> list[str]:
    """Re-derive every census citation at THIS head; empty list = falsified.

    Four ways to fail, each reported rather than absorbed: an entry with no
    evidence, evidence whose entry is gone, a citation whose file/symbol does
    not exist, and a needle that is no longer inside the symbol it is cited for.
    """
    import ast

    census = WRITER_CENSUS if census is None else census
    evidence = CENSUS_EVIDENCE if evidence is None else evidence
    overrides = WRITER_LABEL_OVERRIDES if overrides is None else overrides
    root = REPO_ROOT if root is None else root
    entries = set(census) | set(overrides)
    out: list[str] = []
    for key in sorted(entries - set(evidence)):
        out.append(f"{key}: classed with no re-derivable evidence")
    for key in sorted(set(evidence) - entries):
        out.append(f"{key}: evidence for an entry that does not exist")
    bodies: dict[str, dict[str, str] | None] = {}
    for key in sorted(set(evidence) & entries):
        for citation in evidence[key]:
            rel, symbol, needle = citation
            if rel not in bodies:
                path = root / rel
                try:
                    src = path.read_text(encoding="utf-8")
                except OSError:
                    bodies[rel] = None
                else:
                    lines = src.splitlines()
                    index: dict[str, list[str]] = {}
                    for node in ast.walk(ast.parse(src)):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            index.setdefault(node.name, []).append(
                                "\n".join(lines[node.lineno - 1:node.end_lineno]))
                    bodies[rel] = index
            index = bodies[rel]
            if index is None:
                out.append(f"{key}: cites {rel}, which cannot be read")
                continue
            if symbol not in index:
                out.append(f"{key}: cites {rel}::{symbol}, which that file does "
                           "not define")
                continue
            if not any(needle in body for body in index[symbol]):
                out.append(f"{key}: {rel}::{symbol} does not carry {needle!r} at "
                           "this head")
    return out


def _census_class(writer: str) -> str | None:
    """The class #10541 recorded for ``writer``, or None when unclassified."""
    entry = WRITER_CENSUS.get(writer)
    return entry[0] if entry else None


def _strings(node) -> str:
    """Every string literal in ``node`` — where the Cypher actually lives."""
    import ast

    return "\n".join(
        s.value for s in ast.walk(node)
        if isinstance(s, ast.Constant) and isinstance(s.value, str)
    )


def _callees(node) -> set[str]:
    import ast

    return {
        getattr(c.func, "id", None) or getattr(c.func, "attr", None) or ""
        for c in ast.walk(node) if isinstance(c, ast.Call)
    }


#: Writers whose own Cypher names NO label because the write is delegated to
#: the projection (they hand the vector to the same `:Point` clause
#: `_revise_point` uses) — ONE entry, each with the evidence and each REPORTED
#: in the row. Deliberately not a vocabulary: everything else is derived from
#: the Cypher, so a writer that names `:Document` still trips bullet 2.
WRITER_LABEL_OVERRIDES: dict[str, str] = {
    # `tortoise/api.py::_point` computes the vector and stamps the journal; its
    # Cypher carries no `MERGE (:Label`. It feeds the `:Point` write —
    # `p["embedding"] = vec` is the payload the projection's point clause
    # stores (re-derived in `CENSUS_EVIDENCE`, not cited by line number: the
    # previous pointer, `api.py:318`, was `vec = encode_for_row(` in a
    # DIFFERENT function).
    #
    # ⛔ Keyed by `module::name`, the SAME identity the writer map uses — a bare
    # function name is not an identity: `_point` is a plausible name in any
    # module (this tree already carries `_point_key`, `_point_raw_refs`, …), and
    # a bare-name lookup ASSIGNED `Point` to any same-named writer with no
    # Cypher evidence while the comment above claimed the opposite.
    "tortoise.api::_point": "Point",
    # `#13220` — `tortoise.record_writer::derived_embedding_columns` derives the
    # vector the RECORD stores for `object` / `subject` / `event` / a document's
    # `:Source` row. It reaches the gated seam (`embeddings.encode_for_row`) and
    # binds an `embedding` key, so the derivation classes it a WRITE path whose
    # label no Cypher names — correctly, because there is no Cypher at all: its
    # vector lands in a Postgres COLUMN, and the graph copies are written by the
    # fold's own writers.
    #
    # ⛔ THE OVERRIDE NAMES ONE LABEL BECAUSE THE FIELD IS SINGLE-VALUED, and the
    # choice is stated rather than implied: the other three are separately visible
    # in this very population through the writers that store them on a node —
    # `projection.entities::_upsert_object` (`Object`), `::_upsert_subject`
    # (`Subject`), `::_event_plain_merge` (`Event`) and the document path via
    # `set_embedding_clause("s")` (`Source`) — so an unserved label cannot hide
    # behind this entry. What the override must NOT do is name a label the function
    # never touches. (An earlier cut of this sentence added "which is why it is the
    # first rule in the table" — false: `tortoise.api::_point` sits directly above
    # it, so this is the SECOND entry. The ordering carries no meaning at all; the
    # claim was merely wrong and is struck rather than reworded.)
    "tortoise.record_writer::derived_embedding_columns": "Object",
    # `#13447` — the SEAM itself (`tortoise/derived_embedding.py::encode`) and the
    # rebuild fill (`tortoise/cache_projection.py::fill_missing_row_vectors`) are the
    # two helpers the seam PR added BETWEEN a gate reach and the store. Both reach the
    # gated seam (`encode` is `embeddings.encode_for_row` plus the per-write memo;
    # `fill_missing_row_vectors` derives through `derive_row`), neither issues any Cypher
    # at all, so the derivation classes each a WRITE path whose label no Cypher names —
    # correctly, because the vector they produce is handed to a CALLER (`encode` returns
    # it to `record_writer.derived_embedding_columns` and the graph folds;
    # `fill_missing_row_vectors` returns rows whose `embedding` column the projection
    # stores), and row 2 held PARTIAL on the two of them rather than naming a label.
    #
    # ⛔ SAME SHAPE AS THE ENTRY DIRECTLY ABOVE, so it is falsified the same way: the
    # field is SINGLE-VALUED, and the choice is representative rather than exhaustive —
    # every other label these two feed is separately visible in this population through
    # the writer that stores it on a node (`projection.entities::_upsert_object` →
    # `Object`, `::_upsert_subject` → `Subject`, the Event fold → `Event`, the document
    # path via `set_embedding_clause("s")` → `Source`, and the record rows' own
    # projection through `cache_projection_store_labels()`), so an unserved label cannot
    # hide behind either entry. What an override must NOT do is name a label the function
    # never touches: `Object` is the derived-entity label both of them feed.
    "tortoise.derived_embedding::encode": "Object",
    "tortoise.cache_projection::fill_missing_row_vectors": "Object",
    # `#14483` — the Point content-revision helper (`tortoise/sdk.py::_point_content_revision`)
    # reaches the gated seam (`derived_embedding.encode`) to re-derive a `:Point`'s `embedding`
    # when its `content` changes, and returns the props for the Point store rather than issuing
    # one itself. Its own Cypher is a `MATCH (n:Point {id:$id})` READ, which `_NODE_LABEL`
    # (MERGE|CREATE only) does not credit as a label, so the label it feeds is named here.
    "tortoise.sdk::_point_content_revision": "Point",
    # `#14483` — the consolidated entity door (`tortoise/sdk.py::create_entity`) reaches the gated
    # seam for the `subject` / `object` branches' derived-mirror warm-up and DELEGATES every node
    # store to `_create_entity` / the projection folds. Its single-valued override names `Object`
    # as the representative entity label; the other labels it routes (`Subject` via the same
    # warm-up and `_upsert_subject`, `Event` via `_event_plain_merge`, `Source` via the document
    # fold, `Point` via `_absorbed_point_write`) are separately visible in this population through
    # the writers that store them, so an unserved label cannot hide behind this entry.
    "tortoise.sdk::create_entity": "Object",
    # `#18012` — `tortoise.record_writer::_deferred_sync_record_vector` is the
    # synchronous fallback of the `#17955` deferred record-embedding path: it
    # reaches the gated seam (`derived_embedding.encode` → `encode_for_row`) and
    # RETURNS the vector to `_submit_one_deferred_record_embedding`, which hands it
    # to `_update_record_embedding`. It issues no Cypher and no store at all, so the
    # derivation classes it a WRITE path whose label no Cypher names — the exact
    # shape `#13447` recorded for `derived_embedding::encode` and
    # `fill_missing_row_vectors` (and `#13220` for `derived_embedding_columns`).
    #
    # ⛔ THE OVERRIDE NAMES ONE LABEL BECAUSE THE FIELD IS SINGLE-VALUED, and the
    # choice is representative rather than exhaustive: the record columns this
    # fallback feeds are `public.subject` / `public.object` / `public.event`
    # (`record_writer::_RECORD_DEFERRABLE_EMBEDDINGS`), whose graph labels
    # (`Subject`, `Object`, `Event`) are each separately visible in this population
    # through the writers that store them on a node (`projection.entities::
    # _upsert_subject`, `::_upsert_object`, `::_event_plain_merge`) and through the
    # executed cache-projection arm (`cache_projection_store_labels()`), so an
    # unserved label cannot hide behind this entry. What the override must NOT do is
    # name a label the function never touches: `Object` is the derived-entity label
    # this path feeds, the same representative `derived_embedding::encode` names.
    "tortoise.record_writer::_deferred_sync_record_vector": "Object",
}


#: `{root: {module::name, …}}` — filled by `_embedding_writers`, so the row can
#: say which written labels were assigned rather than derived.
_OVERRIDDEN_BY_ROOT: dict[Path, frozenset[str]] = {}


def embedding_writers() -> dict[str, dict]:
    """Every function that produces a stored vector, and what it writes.

    ``{writer: {"callee", "at", "kind", "label", "callees"}}`` where ``kind`` is
    ``gated`` (reaches ``encode_for_row``), ``ungated`` (produces a vector the
    gate never sees), ``producer`` (a function that computes a vector a
    DIFFERENT function writes — `encode_for_store`'s read/backfill callers, and
    the journal stampers), ``unresolved_write`` (writes one with no recognised
    producer call), ``duplicate`` (two same-named defs in one module) or
    ``unparsed`` (the module would not parse — keyed by PATH, one per module).
    ``writer`` is ``<dotted module>::<function>``, so two writers in different
    modules can never share a key.

    **The label is derived from the Cypher, not from the writer's name.** That
    matters: a name-derived map draws from the same small vocabulary as the
    query path, so its "stored without a query path" set is empty BY
    CONSTRUCTION and the `NOT MET` branch is dead code — a row that cannot come
    back red is machinery, not measurement (this tool's own review, P1). Three
    sources, most local first:

    1. the labels in the function's OWN Cypher literals;
    2. the writer's name stem against the labels its MODULE's Cypher names
       (`_upsert_event` -> `Event`), which is two sources agreeing, not a guess;
    3. otherwise ``UNKNOWN`` — reported, and it holds bullet 2 at `PARTIAL`.

    ``callees`` is the writer's own callee-name set, recorded because a
    declaration's class can be a claim about a ROUTE and a route claim is
    re-derivable from the seam (``declaration_violations``, `#11444`). `#11444`
    adds only this key: `kind`, `label`, `callee` and `at` are unchanged, so
    every existing consumer reads exactly what it read before.
    """

    return _embedding_writers(REPO_ROOT)


def _module_name(path: Path, root: Path) -> str:
    """The DOTTED module path a file is imported as — `tortoise.projection`.

    ⛔ NOT `path.stem`. A stem is the BASENAME, so every package's
    `__init__.py` collapses into `__init__` (8 of them under `tortoise/` today),
    as do `tortoise/monitoring.py` / `tortoise/shared_state/monitoring.py` and
    the two `selfhost.py`. Python's own module identity is the dotted path, and
    a package's module **is** the package: `__init__.py` is *implicitly
    executed, and the objects it defines are bound to names in the package's
    namespace* (docs, the import system §5.2).

    The collapse was not cosmetic: the SECOND writer under a shared key became
    `duplicate`, which `written_labels()` excluded, so a writer whose label
    could not be resolved silently vanished from the set bullet 2 compares
    while bullet 2 still read `MET` (this tool's own review, P2).
    """
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


#: The label a COLLIDED writer carries. One spelling, because `written_labels()`
#: maps every `duplicate` onto it — the stored `label` is never read for one.
DUPLICATE_LABEL = "UNKNOWN(duplicate writer name)"

#: The label a writer declared `LABELS_AT_RUNTIME` carries in the SCORED map (`#11492`). It is an
#: `UNKNOWN…` spelling on purpose: the value is not a label, so it must never reach the
#: served-set comparison as one, and the row's hold set is built from exactly this prefix.
AT_RUNTIME_LABEL = "UNKNOWN(labels decided at runtime)"

#: A PARTIAL measurement's prefix — a writer whose own Cypher names MORE than one label
#: (`_embedding_writers`' `UNKNOWN(two labels: …)` shape). It is a MEASUREMENT, not a gap, so a
#: declaration may not narrow it (`#11492`): the row holds and names it.
#: ⛔ SCOPED TO THE KIND THAT REACHES IT (`#11495` review, measured). That shape is produced on the
#: `gated` / `ungated` path only. An `unresolved_write` writer's own multi-label reading is
#: FLATTENED to `UNKNOWN(unresolved producer)` by `written_labels` before the hold set is computed,
#: so it never enters `partial` and its DECLARATION is the only reading row 2 scores — that entry is
#: bounded by `#11530`'s completeness pin, not by this hold. Do not cite `_event_plain_merge` /
#: `_rebuild_all_replay` as examples of the narrowing this constant forbids: both are
#: `unresolved_write`, so both are resolved by declaration, which is the designed answer.
PARTIAL_LABEL_PREFIX = "UNKNOWN(two labels"


@functools.lru_cache(maxsize=8)
def _embedding_writers(root: Path) -> dict[str, dict]:
    writers: dict[str, dict] = {}
    overridden: set[str] = set()

    def _put(key: str, entry: dict) -> None:
        """Record a writer, applying the COLLISION rule at every exit.

        ⛔ ONE door for all four exits (`#10519`'s review, P3). Three of them
        used to assign `writers[key]` DIRECTLY and only the fourth consulted
        the guard, so when the FIRST definition of a key was `gated`/
        `ungated`/`producer` and a LATER one was an `unresolved_write` or a
        two-label writer, the later entry silently OVERWROTE the earlier one
        and `kind` never became `"duplicate"`: bullet 1's duplicate note never
        fired (`score_rule_bullet`'s `duplicates` read `[]`) and
        `score_path_bullet` reported the collision as an ordinary unresolved
        producer. The verdict therefore depended on `ast.walk` order — the
        reverse order DID report it.
        """
        if key in writers:
            writers[key] = {
                "callee": entry["callee"],
                "at": entry["at"],
                "kind": "duplicate",
                "label": DUPLICATE_LABEL,
                "callees": entry.get("callees", frozenset()),
            }
            # The override's label did not survive the collision, so it must
            # not be REPORTED as one used (`score_path_bullet` prints
            # `_overridden_writers() & set(written_labels())`).
            overridden.discard(key)
            return
        writers[key] = entry

    seam_module = root / "tortoise/embeddings.py"
    for path in sorted((root / "tortoise").rglob("*.py")):
        if path == seam_module:
            continue  # the primitives themselves are not write paths
        rel = path.relative_to(root).as_posix()
        module = _module_name(path, root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            # ⛔ Keyed by the PATH, not by one shared sentinel: N modules that
            # will not parse used to collapse into a single `UNPARSEABLE`
            # entry carrying ONE path, so the row named a hole it could not
            # locate and the rest were unreported (this tool's own review, P3).
            writers.setdefault(f"UNPARSEABLE:{rel}", {
                "callee": "", "at": rel, "kind": "unparsed",
                "label": "UNKNOWN", "callees": frozenset(),
            })
            continue
        module_labels = {lab for _v, lab in _NODE_LABEL.findall(_strings(tree))}
        # The MODULE's import aliases, computed once per FILE: an alias map rebuilt inside the
        # per-function loop below would walk the whole tree once per writer (`#11274`).
        # ⛔ OWN-SCOPE ONLY, and filtered by module-scope bindings (#12020 round 4): the previous
        # `_import_aliases(tree)` descended into every function body, so a SIBLING's import became
        # this writer's alias and a sibling's `encode_for_row` classed it `gated` — outside
        # `NEEDS_A_DECLARATION`, i.e. the writer stopped owing a declaration.
        module_aliases = _import_aliases(tree)
        # ⛔ `#12020` round 7: the module-scope shadow filter is `_keep_shadowed_aliases`', NOT a
        # blanket drop — a blanket drop deleted a real clause-builder writer from the population
        # (the `#11274` fail-open) for three idiomatic rebindings that still reach the builder.
        module_aliases = _keep_shadowed_aliases(module_aliases, _scope_bound_names(tree))
        file_src = path.read_text(encoding="utf-8")
        lines = file_src.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            # ⛔ `#11274`: the writer's import ALIASES, so an aliased call is the reach it really is —
            # both for the gate class below and for the write predicate above. Without this an
            # aliased `encode_for_row` reds the population as an unresolved producer (a false
            # declaration owed) and an aliased clause builder is a SILENT MISS (a false `bypass`
            # answer, the direction that matters).
            # ⛔ ⛔ RANK ACROSS THE MERGE, not only within it (`#12020` round 8 cycle 5, P1). A plain
            # `{**module_aliases, **writer_aliases}` lets a WRITER-scope binding overwrite the
            # module's whatever its rank — and a writer-scope import is not automatically the live
            # one: the PR's own pins use `if TYPE_CHECKING:` for exactly this idiom, so a DEAD
            # writer-scope seam import beat a live module-level BUILDER alias and the writer measured
            # `gated` (outside `NEEDS_A_DECLARATION`). ⛔ Measured at `origin/main` `f33f5e2c32`: that
            # arm reads `gated` there as well (plain `{**module, **writer}`), and the rank-1 variant
            # reads `ungated` — so these are a pre-existing HIDE and a pre-existing DEMOTION this rule
            # closes, NOT a regression against `main` (the rebase review measured the earlier wording
            # false). Ranks are the
            # same ones `_import_aliases` uses for a same-scope collision, so the resolution cannot
            # depend on WHICH map a binding came from either.
            aliases = dict(module_aliases)
            for _name, _canon in _import_aliases(node).items():
                _previous = aliases.get(_name)
                # ⛔ `_previous is None` FIRST, not `rank(canon) > rank(aliases.get(name, ""))`: an
                # absent key is not rank 0, it is "no binding" — and a SEAM alias IS rank 0, so the
                # sentinel silently dropped every writer-level seam import (measured: the
                # `closure_scoped_alias` blind shape flipped from `gated` to `{}`).
                if _previous is None or _alias_preference(_canon) > _alias_preference(_previous):
                    aliases[_name] = _canon
            # ⛔ `#12020` round 3: an alias the writer REBINDS is not that reach. Measured —
            # `from … import encode_for_row as _enc` followed by a writer-local `_enc = lambda p: p`
            # still credited `encode_for_row`, classing a writer that never reaches the gate as
            # `gated` (a declaration owed by nobody) where it had been `unresolved_write`. Dropping
            # a shadowed alias is the under-credit direction, which is the safe one for a GATE
            # spelling — and the wrong one for a clause builder, which is why the same split lives
            # in `_keep_shadowed_aliases` (`#12020` round 7).
            shadowed = _locally_bound(node)
            if shadowed:
                aliases = _keep_shadowed_aliases(aliases, shadowed)
            # …and only a BARE-`Name` call can bind an import alias (`client._enc(x)` cannot).
            called = _callees(node) | {aliases[name] for name in _named_callees(node)
                                       if name in aliases}
            # The function's own text by LINE RANGE — `ast.get_source_segment`
            # re-splits the whole file per call, which cost 90 s on this tree.
            source = "\n".join(lines[node.lineno - 1:node.end_lineno])
            kind: str | None = None
            # ⛔ `#13447`: the seam MODULE's own calls are the same gate — see
            # `SEAM_MODULE`. Credited before the ungated set, because a writer that
            # reaches `derived_embedding.encode` HAS reached `encode_for_row`.
            seam_module_calls = _seam_module_calls(node, aliases)
            if SEAM_CALL in called or seam_module_calls:
                callee, kind = SEAM_CALL, "gated"
            elif set(UNGATED_CALLS) & called:
                callee = sorted(set(UNGATED_CALLS) & called)[0]
                kind = "ungated"
                # The write clause is a CALL (`set_embedding_clause("n")`) or a
                # CONTAINER KEY (`record["embedding"] = …`), so this reads the
                # function's SOURCE *and* its AST, not its string literals —
                # measured: reading only literals classed
                # `session_indexer.main` (which does write) as a producer and
                # hid a real ungated write path.
                if not _writes_an_embedding(node, source, aliases):
                    kind = "producer"  # computes it; another function writes it
            else:
                # No recognised producer call: if it still WRITES an embedding,
                # the chain it uses is outside this vocabulary and the row would
                # otherwise report `OUTSIDE the gate: 1` for a tree with three
                # (review round 5, P2 — measured: 17 functions carry an
                # embedding-write clause, 9 of them were absent from this map).
                if kind is None and _writes_an_embedding(node, source, aliases):
                    _put(f"{module}::{node.name}", {
                        "callee": "unrecognised",
                        "at": f"{rel}:{node.lineno}",
                        "kind": "unresolved_write",
                        "label": "UNKNOWN(unresolved producer)",
                        # The writer's OWN callee names — recorded so a
                        # declaration's ROUTE claim can be re-derived from the
                        # seam instead of taken on the register's word (#11444).
                        "callees": frozenset(called),
                    })
                continue
            own = _strings(node)
            pairs = _NODE_LABEL.findall(own)
            labels = {lab for _v, lab in pairs}
            if len(labels) == 1:
                label = labels.pop()
            elif len(labels) > 1:
                # Two labels in one writer's Cypher: picking one would report a
                # stored label as covered while the other may be unserved.
                # ⛔ BUILT FROM `PARTIAL_LABEL_PREFIX`, never a hand-retyped copy of it
                # (`#11495`'s review, measured). This line used to spell the literal out, and
                # `scored_labels()`'s `out["partial"]` arm —
                # `label.startswith(PARTIAL_LABEL_PREFIX)` — is its ONLY consumer, so
                # drifting the two apart left the WHOLE suite green (retyping just this line to
                # `"UNKNOWN(2 labels: "` kept 194 passed, 2 skipped) while a two-label
                # MEASUREMENT silently stopped being held, and a declaration could then narrow it
                # before the served-set comparison and read `MET`. That is the false PASS this
                # row's comment above exists to forbid. Deriving from the constant makes that
                # drift impossible rather than merely tested.
                label = f"{PARTIAL_LABEL_PREFIX}: " + ",".join(sorted(labels)) + ")"
                _put(f"{module}::{node.name}", {
                    "callee": callee, "at": f"{rel}:{node.lineno}",
                    "kind": kind, "label": label,
                    "callees": frozenset(called),
                })
                continue
            else:
                stem = (node.name[len("_upsert_"):]
                        if node.name.startswith("_upsert_") else node.name)
                hits = {lab for lab in module_labels
                        if stem.lower().endswith(lab.lower())}
                label = hits.pop() if len(hits) == 1 else "UNKNOWN"
            # ⛔ Keyed by the DOTTED module path, not by the file's stem: a bare
            # name merges two writers across modules (last-path-wins, no
            # sentinel) and silently SHRINKS both rows — `main` is exactly such
            # a name, and it is the only ungated entry today. A STEM is not a
            # module: it collapses every package `__init__.py` into `__init__`
            # (review round 5, P2).
            key = f"{module}::{node.name}"
            if label == "UNKNOWN" and key in WRITER_LABEL_OVERRIDES:
                # The label is recorded, and `score_path_bullet` reports it as
                # an OVERRIDE (not a Cypher derivation) by matching the SAME
                # `module::name` key — so a same-named writer in another module
                # cannot silently inherit it (review round 10, P3: the lookup
                # was `node.name`, so it could).
                label = WRITER_LABEL_OVERRIDES[key]
                overridden.add(key)
            _put(key, {
                "callee": callee,
                "at": f"{rel}:{node.lineno}",
                "kind": kind,
                "label": label,
                "callees": frozenset(called),
            })
    _OVERRIDDEN_BY_ROOT[root] = frozenset(overridden)
    return writers


def _overridden_writers() -> set[str]:
    """Writers whose label came from a documented OVERRIDE, not from Cypher."""
    return set(_OVERRIDDEN_BY_ROOT.get(REPO_ROOT, frozenset()))


def _write_seams_that_embed() -> dict[str, str]:
    """The GATED seams only: ``{writer: file:line}`` for `#5008`'s call sites."""
    return {w: d["at"] for w, d in embedding_writers().items() if d["kind"] == "gated"}


#: Where a "shipped default" for a flag would live. Searched, not assumed:
#: `measure()` clears the ambient env so a lane's own shell cannot make a gate
#: read as enforced, which also means the ambient value can NEVER answer "is
#: this shipped on" (review round 3, P2). `#10996`: the clearing now writes the
#: explicit OFF value instead of unsetting, because `TORTOISE_VALUE_GATE`
#: defaults ON — a distinction this surface has to make, since "unset" is no
#: longer an OFF spelling.
CONFIG_SURFACES: tuple[str, ...] = (
    ".env.example",
    "compose.yaml",
    "compose.yml",
    "docker-compose.yml",
    "docker-compose.yaml",
    "Dockerfile",
    "fly.toml",
    "entrypoint",
    "config",
    ".github/workflows",
)

#: The subset of `CONFIG_SURFACES` a DEPLOYED PROCESS's environment can actually be
#: built from — the population `#11455` requires the row-1 condition to speak for.
#: The other three are kept in the walk (and reported per surface) but they cannot
#: arm a deployment:
#:
#: * `.env.example` is a TEMPLATE. Compose reads `.env` for `${VAR}` interpolation
#:   in the compose file and for nothing else; a variable reaches the CONTAINER
#:   only through `environment:` or an `env_file:` entry — and this repo's
#:   `docker-compose.yml` declares `environment:` with **no** `env_file:` (measured
#:   2026-11-07: `rg -n 'env_file' docker-compose.yml` → no match). So the template
#:   arming the flag says nothing about what `docker compose up` gets.
#: * `config/` is repository/tooling configuration and documentation (the flag's
#:   own description lives in `config/v4-mechanisms.yml`); nothing reads it into a
#:   container's environment.
#: * `.github/workflows` runs CI, not a deployment.
#:
#: ⛔ This is a READING of the surfaces, not a removal from them: `#11455`
#: forbids dropping `.env.example` from the walk, because a walk that skipped it
#: would report `set ON in: none` over a tree that arms it.
#:
#: ⛔ **The reading is per FILE, not per surface root** (fresh review of PR #12016,
#: P2). `Dockerfile` is a CLASS: this repo builds its two deployed images from
#: `Dockerfile.hosted` (`deploy-hosted.yml` builds it) and `Dockerfile.selfhost`
#: (`docker-compose.yml`'s `build.dockerfile`), and an exact-filename walk read
#: NEITHER — the surface reported `ABSENT` while two image build files shipped,
#: and `deployment["on"]` could read `True` off an armed compose file while the
#: hosted image shipped the gate off: the `#11455` false PASS one surface-pair
#: over, materialising the moment `#11086` arms the compose file.
#:
#: ⚠️ **The population is the deployment files that build/run THIS repo's Tortoise
#: process — not every compose file and not every channel this repo has.** Two
#: boundaries, both deliberate:
#:
#: * Sub-application compose files — `apps/graph-viz/docker-compose.yml` (a FalkorDB
#:   sidecar for the viz) and `integrations/crm/twenty/docker-compose.yml` (the
#:   Twenty CRM stack) — deploy OTHER services; nothing in them runs the Tortoise
#:   image or reaches `encode_for_row`, so they are not in the population. Named here
#:   so the boundary is a decision rather than a missed glob.
#: * The COMPOSE OVERRIDE family (`docker-compose.override.yml`, and any
#:   `docker-compose.<stage>.yml`). Compose auto-merges it over the base, so it is a
#:   deployment input — but it is a PATCH, not a second independent file: an override
#:   that sets nothing INHERITS the base's `ENV` instead of disarming it. This walk
#:   reads every deployment file as an independent "does this file arm it" question
#:   (the reading the compose→image INHERITANCE above also needs), which is the wrong
#:   question for a patch — globbing the family in would make a SILENT override red
#:   the deployment reading while the merged view is armed. ⛔ AND THE INVERSE
#:   DIRECTION FAILS OPEN, which is the one that costs a false PASS (`#12070` item 8):
#:   an override that DISARMS an armed base merges LAST, so the deployed process has
#:   the gate OFF while this per-file reading sees the base's `ON` and reports
#:   `deployment["on"] is True`. Doing it right needs compose merge ORDER, which is
#:   `#12022`'s shape (it already owns the other
#:   channels a deployed process's environment comes from), so it is a named gap here
#:   rather than a half-implemented glob. Latent today: `git ls-files | grep -iE
#:   'compose\.(override|prod|dev|local)'` is empty.
#:
#: ⛔ **`fly.toml` and `entrypoint.sh` USED TO BE the third boundary, and that is
#: exactly the defect `#12022` removed.** They were named as "outside
#: `CONFIG_SURFACES`" with a documented reason (a TOML `[env]` reader did not
#: exist), and the row note then said "every existing deployment file is armed"
#: over a population that excluded two channels a deployed process really takes
#: its environment from: `fly.toml`'s `[env]` table reaches the Fly machine's
#: process the way an image `ENV` does, and `entrypoint.sh` `export`s runtime
#: defaults and is executed by the image. Both are walked now, and neither is
#: named by a fixed path here: the manifest TYPES are declared and the FILES are
#: discovered from the manifests themselves (`_image_build_files`, `_fly_manifests`,
#: `_entrypoint_scripts`, all below). ⛔ A fixed path list is HOW those two were
#: missed — the next channel (a `Procfile`-shaped runner, a second Fly manifest)
#: is found by its manifest, not by someone remembering to add a string here.
DEPLOYMENT_SURFACES: tuple[str, ...] = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yml",
    "docker-compose.yaml",
    "Dockerfile",
    "fly.toml",
    "entrypoint",
)

#: The files the `Dockerfile` surface stands for. An `ENV` in any image build file
#: reaches the running container's environment, so each variant is a deployment
#: input of its own — a single armed variant must not stand in for the rest.
#:
#: ⚠️ The glob is REPO-ROOT-scoped (`REPO_ROOT.glob`), and that is a boundary like
#: the two above rather than an unstated truth: a NESTED image file
#: (`docker/Dockerfile.prod`, which a compose `build.dockerfile:` can reference)
#: is outside both this glob and the walk, so moving the images out of the root
#: would leave the surface reading `ABSENT` while `deployment["on"]` could still
#: read `True` off armed root files — the same false-PASS class the per-FILE
#: reading exists for. Latent today: the only tracked image files are the two root
#: ones (`git ls-files | grep -i dockerfile` → `Dockerfile.hosted`,
#: `Dockerfile.selfhost`). Named here so a later move is visible rather than silent.
IMAGE_BUILD_GLOB = "Dockerfile*"

#: The Fly manifest(s). Fly's own convention names the file `fly.toml` (and
#: `fly.<app>.toml` for a multi-app repo), so the GLOB is the discovery and the
#: platform is the authority — there is no repo-local name to remember (#12022).
#: A `fly*.toml` in this tree is read for its `[env]` table only: `[build]`,
#: `[[services]]`, `[deploy]` and the rest are platform configuration whose keys
#: are NOT a process's environment, which is why the reader is table-scoped.
FLY_MANIFEST_GLOB = "fly*.toml"

#: The compose BASE files, by their conventional names. The compose-family glob is
#: deliberately NOT widened: `docker-compose.override.yml` and any
#: `docker-compose.<stage>.yml` are PATCHES that compose merges over a base (see the
#: boundary in `DEPLOYMENT_SURFACES`), so globbing the family in would read a
#: silent override as an unarmed deployment while the MERGED view is armed.
#: ⛔ AND THE OTHER DIRECTION IS THE ONE THAT FAILS OPEN (`#12070` item 8, fresh
#: review of PR #12474): an override that DISARMS an armed base merges LAST, so the
#: real deployment has the gate OFF while this per-file reading sees the base's `ON`
#: and publishes `deployment["on"] is True`. Excluding the family is what keeps that
#: false PASS out of the verdict, and it is why the exclusion is a documented
#: boundary rather than an oversight — a later "completeness" fix that globbed the
#: family in would have to model merge ORDER before it could be correct.
#: ⛔ The compose DEFAULT filename matters and used to be missing: Docker's CLI
#: reference says compose *"traverses the working directory and its parent
#: directories looking for a `compose.yaml` or `docker-compose.yaml` file"* — so
#: `compose.yaml`/`compose.yml` is the FIRST choice, not a variant. Measured: a
#: directory holding only `compose.yaml` resolves under a bare `docker compose
#: config`. A tree whose only compose file is `compose.yaml` was therefore INVISIBLE
#: to this walk — neither read nor HELD — and a disarm inside it never reached row 1
#: (a fail-open, and the exact opposite of the "computed population" claim below).
COMPOSE_BASE_NAMES: tuple[str, ...] = ("compose.yaml", "compose.yml",
                                       "docker-compose.yml", "docker-compose.yaml")

#: The TOML table a deployed process's environment comes from. Fly reads `[env]`
#: into the machine's environment; `[build.args]` reaches the BUILD, never the
#: process, so a flag set there is not a shipped default.
TOML_RUNTIME_ENV_TABLE = "env"

#: The Dockerfile instructions that name what the image RUNS — the entrypoint is
#: discovered from them, never from a fixed `entrypoint.sh` (#12022).
_EXEC_INSTRUCTIONS = ("ENTRYPOINT", "CMD")


#: ── Deployment-channel DISCOVERY (#12022) ────────────────────────────────────
#: ⛔ These four functions exist because a POPULATION ASSEMBLED FROM A FIXED PATH
#: LIST is how two real channels were missed: `fly.toml`'s `[env]` table and the
#: container `entrypoint.sh`. The declared thing here is the set of manifest
#: TYPES the walk understands; the FILES are read out of the manifests, so a
#: renamed entrypoint, a second image file or a `fly.<app>.toml` moves the walk
#: with it. The settled practice is the same one: parse the config, do not grep a
#: remembered path (compose-spec, `docker compose config`, `kustomize build` and
#: `systemd-analyze` all normalise the manifest rather than accept a hand-list).
#:
#: ⚠️ The bound, stated rather than implied: a channel whose manifest this module
#: does not understand (a Kubernetes `envFrom`, a systemd `EnvironmentFile=`) is
#: still invisible. Discovery cannot report a format it has no reader for; the
#: mitigation is that the supported TYPES are named in one place (this comment and
#: `DEPLOYMENT_SURFACES`) instead of being spread across a path list.

def _repo_files(rel_glob: str) -> list[Path]:
    """Repo-root files matching ``rel_glob``, sorted — the walk's discovery step."""
    return sorted(p for p in REPO_ROOT.glob(rel_glob) if p.is_file())


def _image_build_files() -> list[Path]:
    """Every image build file at the repo root (`Dockerfile*`)."""
    return _repo_files(IMAGE_BUILD_GLOB)


def _fly_manifests() -> list[Path]:
    """Every Fly manifest at the repo root (`fly*.toml`)."""
    return _repo_files(FLY_MANIFEST_GLOB)


def _compose_files() -> list[Path]:
    """The compose BASE file compose SELECTS — ONE, not every present name.

    ⛔ Compose chooses a single base file by fixed precedence (`COMPOSE_BASE_NAMES`,
    measured against the binary: with `compose.yaml` and `docker-compose.yml` both
    present it warns *"Found multiple config files with supported names … Using
    compose.yaml"*; with `docker-compose.yml` and `docker-compose.yaml` it takes
    `docker-compose.yml`). Measuring every present name invents deployment files that
    do not exist: measured on `compose.yaml` `"1"` + `docker-compose.yml` `"0"`, the
    walk reported `files {compose.yaml: ON, docker-compose.yml: OFF}`, `on: False` —
    a false HOLD on any tree mid-migration — and attributed a disarm to a file the
    deployment never reads. The superseded names are REPORTED
    (`_compose_superseded_files`), never counted as deployment files.
    """
    for name in COMPOSE_BASE_NAMES:
        target = REPO_ROOT / name
        if target.is_file():
            return [target]
    return []


def _compose_superseded_files() -> list[Path]:
    """Compose base files that exist but are NOT the one compose selects.

    They are recognised and reported (`discover_deployment_channels` puts each in
    `non_env` with the reason), so they neither vanish silently nor decide a reading:
    a deployment does not read them.
    """
    selected = _compose_files()
    if not selected:
        return []
    return [REPO_ROOT / name for name in COMPOSE_BASE_NAMES
            if (REPO_ROOT / name).is_file() and (REPO_ROOT / name) != selected[0]]


#: How long a resolver may take. Generous: `compose config` parses and interpolates
#: a large file, and a timeout is reported as `UNRESOLVED`, never as silence.
RESOLVER_TIMEOUT_S = 120

#: The ONLY environment a resolver is allowed to see.
#: ⛔ Compose interpolates `${VAR}` from the SHELL first and the project `.env`
#: second, so a lane's exported flag leaks straight into the resolved value:
#: measured — `FLAG=0` in the environment turns `FLAG: "${FLAG:-1}"` into `"0"`.
#: The reading row 1 asks for is the SHIPPED config's, which is the same doctrine
#: `measure()` applies to the process env (`#10996`): a lane's export is not a
#: default. This list deliberately does not try to enumerate "variables that could
#: interpolate into the flag": it drops the ambient environment wholesale.
#:
#: ⛔ THE PROJECT `.env` IS **NOT** A SHIPPED INPUT, and an earlier revision of this
#: comment said it was. `.env` is gitignored (`.gitignore:30`) and untracked, so it is
#: a MACHINE-LOCAL file — and following this repo's own documented setup step
#: (`cp .env.example .env`, and `.env.example:1644` sets `TORTOISE_EMBED_GATE=1`)
#: CREATES one. Measured on a fixture with `FLAG: "${FLAG:-0}"`: no `.env` → `"0"`;
#: with `.env` containing `FLAG=1` → `"1"`. A published DoD reading that flips on an
#: untracked local file is exactly the leak this list exists to stop, so the
#: resolver also runs with `COMPOSE_DISABLE_ENV_FILE=1` (see `_resolver_env`).
#: `.env.example` is the shipped template; `.env` is the developer's copy of it.
RESOLVER_ENV_ALLOW = frozenset({
    "PATH", "HOME", "TMPDIR", "TMP", "LANG", "LC_ALL",
    "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
})

#: The compose resolver, named ONCE so the row text and the runner cannot drift apart.
#: ⛔ `--no-consistency` is load-bearing for an INSTRUMENT: it asks compose to RESOLVE
#: the model, not to certify that the project is deployable. Without it a service that
#: carries an `environment:` but no `image:`/`build:` is refused with *"service \"t\" has
#: neither an image nor a build context specified"* (measured), so a manifest whose
#: ENVIRONMENT is perfectly resolvable reads as `UNRESOLVED` — the collapse this lane
#: exists to remove, one layer down. A syntax error or a failed interpolation still
#: exits non-zero and is still `UNRESOLVED`.
#: ⛔ TWO resolves, and the split is load-bearing in BOTH directions. `docker compose
#: config` OMITS every `profiles:`-gated service unless a profile is enabled, so one
#: resolve answers two different questions depending on the flag and neither answer is
#: safe alone:
#:
#:   * the DEFAULT set is what a plain `docker compose up` STARTS. Only it can ARM the
#:     row: a truthy value inside a profile-gated service does not arm a deployment
#:     that never starts that service. Measured: `{app: {}, debug-shell: {profiles:
#:     [debug], environment: {FLAG: "1"}}}` — plain `up` starts `['app']` with no
#:     FLAG, while `--profile '*'` shows `debug-shell=1`. Treating the second as an arm
#:     publishes "armed" over a deployment that is OFF (`#11455`'s false-PASS class).
#:   * the ALL-PROFILES set is the only place a DISARM inside a profiled service can be
#:     seen — the previous review's finding. Without it such a `0` vanished and the
#:     file read ARMED. So it BLOCKS an arm, and it never creates one.
#:
#: Hence: default resolves the verdict, all-profiles may only DISARM or report. A
#: supplementary resolve that REFUSES (measured: a profiled dev service referencing a
#: gitignored `env_file` that is absent makes `--profile '*'` exit 1 while the default
#: set resolves fine) is a WARNING, not `UNRESOLVED` for the whole file — converting
#: the file would discard an arm the walk did measure on the default set, i.e. a false
#: HOLD, the mirror of the fail-open.
COMPOSE_RESOLVER = "docker compose -f <file> config --format json --no-consistency"
COMPOSE_RESOLVER_ALL_PROFILES = ("docker compose --profile '*' -f <file> config "
                                 "--format json --no-consistency")
#: ⛔ `--local --toml -c <file>` are all three load-bearing. flyctl's own docs for
#: `fly config show`: *"The configuration is presented by default in JSON format. The
#: configuration data is retrieved from the Fly service."* — so a bare `fly config
#: show` (a) fetches over the NETWORK with credentials, and (b) resolves flyctl's
#: DEFAULT `fly.toml` rather than the manifest under measurement, so a tree holding both
#: `fly.toml` and `fly.staging.toml` publishes one file's `[env]` as the other's.
#: `--local` = *"Parse and show local fly.toml file instead of fetching from the Fly
#: service"*, and `-c/--config` names the file. `--toml` asks for the format the
#: output is then verified as, instead of a JSON rendering that could never parse.
FLY_RESOLVER = "fly config show --local --toml -c <file>"
TOML_RESOLVER = "tomllib [env]"



#: ── Deployment-channel DISCOVERY (`#12549`, extending `#12022`) ───────────────
#: ⛔ Row 1's word is **every**. A population assembled from a list of remembered
#: names makes that word an assertion; a COMPUTED one makes it a measurement. So the
#: walked set is derived here — compose bases, `Dockerfile*`, `fly*.toml` and the
#: entrypoints those manifests name — and every OTHER manifest type that really does
#: carry a deployed process's environment is looked for as well:
#:
#:   * a discovered channel with **no reader here** HOLDS the row, named, with the
#:     file that caused it. It must not vanish: `docker-compose.override.yml`
#:     merging over a base is exactly the shape `#12070` item 8 records as failing
#:     OPEN (the override's disarm merges LAST), and the exclusion was a COMMENT
#:     until this lane made it a CHECK.
#:   * a manifest type that carries **no environment at all** is declared here too,
#:     so its absence from the walk is a decision a reader can see rather than an
#:     omission nobody can tell from a glob that missed.
#:
#: ⚠️ Declared bound: this is a list of manifest TYPES, not a parser of arbitrary
#: deployment systems. A channel whose manifest type is in neither tuple is still
#: invisible — but the types this repo can plausibly grow are enumerated rather than
#: implied, which is the `#11437`/`#11541` discipline (`test_a_declared_bound_names_…`).
UNREAD_ENV_CHANNEL_GLOBS: tuple[tuple[str, str], ...] = (
    # ⛔ BOTH SPELLINGS, because the compose DEFAULT filename is `compose.yaml`. The
    # guard below the base-name change has to follow the name, or the fix that made
    # `compose.yaml` VISIBLE opens the hole its `docker-compose.*` twin already closes:
    # measured on `compose.yaml` armed `"1"` + `compose.override.yaml` disarming `"0"`
    # — default discovery (what a real `docker compose up` reads) resolves `"0"`, while
    # the walk's `-f compose.yaml` resolves `"1"` (an explicit `-f` SUPPRESSES the
    # auto-merge). So the row published ARMED over a deployment whose gate is OFF, and
    # the override was not in `unread` either, so nothing held the row.
    ("compose.override.yml", "compose OVERRIDE — merge ORDER decides the value"),
    ("compose.override.yaml", "compose OVERRIDE — merge ORDER decides the value"),
    ("compose.*.yml", "compose stage/override file — merge ORDER decides the value"),
    ("compose.*.yaml", "compose stage/override file — merge ORDER decides the value"),
    ("docker-compose.override.yml", "compose OVERRIDE — merge ORDER decides the value"),
    ("docker-compose.override.yaml", "compose OVERRIDE — merge ORDER decides the value"),
    ("docker-compose.*.yml", "compose stage/override file — merge ORDER decides the value"),
    ("docker-compose.*.yaml", "compose stage/override file — merge ORDER decides the value"),
    ("**/*.service", "systemd unit — `Environment=`/`EnvironmentFile=` set the process env"),
    ("**/*.timer", "systemd unit — `Environment=`/`EnvironmentFile=` set the process env"),
    ("**/kustomization.yaml", "kustomize — `configMapGenerator`/`envs:` set the process env"),
    ("**/kustomization.yml", "kustomize — `configMapGenerator`/`envs:` set the process env"),
    ("**/Chart.yaml", "helm chart — `values.yaml` sets the process env"),
)

#: Manifests that are RECOGNISED and carry **no** environment, so discovering one
#: must NOT hold the row. Declared rather than left out: the difference between
#: "checked and it cannot arm anything" and "nobody looked" is the whole point.
NON_ENV_MANIFEST_GLOBS: tuple[tuple[str, str], ...] = (
    ("Procfile", "names a COMMAND only — Heroku/Railway config vars live on the platform"),
    ("runtime.txt", "names a runtime VERSION only — no environment"),
)

#: Directories a recursive manifest glob never enters: a virtualenv or a vendored
#: tree is not this repo's deployment config, and walking one makes the check slow
#: enough that a lane skips it.
#: ⛔ `.worktrees` is in this set for CORRECTNESS, not speed. Every lane works in a
#: git worktree under `<repo>/.worktrees/<lane>/`, so a recursive `**/Chart.yaml`,
#: `**/kustomization.yaml` or `**/*.service` glob reaches OTHER lanes' checkouts —
#: including branches that add such a manifest. Those files are not part of the tree
#: being measured, but finding one makes `deployment["measured"]` False and HOLDS row
#: 1, so one lane's in-flight change would silently hold the row for every other lane
#: (measured: `discover_deployment_channels()` walked `.git` and every sibling worktree
#: and took 14.3 s per call on this checkout). The walk is bounded to the measured
#: tree instead.
_DISCOVERY_PRUNE = frozenset({".git", ".worktrees", ".venv", "venv", "node_modules",
                              "__pycache__", ".tox", ".mypy_cache", ".ruff_cache"})


#: The channels this module CONVERTS, and the reader each one gets. Published in the
#: note so a reader can see which grammar is answered by which tool (`#12549`).
CHANNEL_READERS: tuple[tuple[str, str], ...] = (
    ("compose", COMPOSE_RESOLVER),
    ("fly", f"{FLY_RESOLVER} (else {TOML_RESOLVER})"),
    ("dockerfile", "line reader: ENV/ARG — DECLARED, not converted"),
    ("entrypoint", "line reader: shell export — DECLARED, not converted"),
)

#: ⚠️ **Declared host dependence, same discipline as the Fly channel's**: the compose
#: channel is answered by the `docker` binary, so a box WITHOUT `docker compose` makes
#: every compose file `UNRESOLVED` and holds row 1 on every tree. That is a fail-closed
#: reading (never a false PASS), and it is declared here rather than discovered by a
#: reader wondering why the row is held on a bare box.
#:
#: ⚠️ **What it COSTS, measured rather than estimated** (fresh review, P2 — the sentence
#: this replaces said "TWO spawns per compose file … which is why the per-file result is
#: not re-resolved by any caller", and both halves were false). Each `_compose_channel`
#: call spawns the resolver **twice** (the default set and the all-profiles set, see
#: `COMPOSE_RESOLVER_ALL_PROFILES`), and **twice more** when the file carries a blank
#: value, because the per-key blank question needs the `--no-interpolate` model of each
#: (`_compose_blank_declarations`). And the callers DO re-resolve: `_channel_for` in the
#: deployment walk, `_entrypoint_scripts` and `_compose_build_refs` each ask
#: independently — plus the per-surface walk — so one compose file costs **8 spawns**
#: armed and **10** on the blank path (counted, not estimated). The number is stated
#: because a reader deciding whether to thread a resolved reading through needs it, not
#: because it is small; on this box it is most of the suite's 220 s.
COMPOSE_CHANNEL_HOST_DEPENDENCE = (
    "requires `docker compose` on the host; absent ⇒ every compose file is UNRESOLVED "
    "and row 1 HOLDS (fail-closed, never a false PASS)")

#: The two channels phase 1 does NOT convert, one row each, naming the shape it
#: cannot see and why — so the bound is a published reading rather than a silence.
#: (The `#11437`/`#11541` discipline: a declared bound says *"this named shape was
#: not measured"*, never *"nothing was measured"*.)
DECLARED_CHANNEL_BOUNDS: tuple[dict[str, str], ...] = (
    {
        "channel": "dockerfile",
        "reader": "line reader: ENV/ARG",
        "cannot_see": ("an `ARG`-substituted `ENV` — `ARG V=0` then "
                       "`ENV FLAG=$V` — which is HELD `UNMEASURED` and reported, "
                       "never scored"),
        # ⛔ A `cannot_see` CLAUSE CAN ONLY DESCRIBE AN UNDER-REPORT, and this shape
        # was published as one — the opposite of what the reader does (fresh review
        # of PR #12902, cycle 5, P1). The reader has no `FROM`/stage model, so it
        # reads a NON-FINAL stage's `ENV` as the file's value and the file reads
        # `ON` while the image ships without it. That is a FALSE ARM, so it gets its
        # own field and its own verb in the note: a reader who is told "cannot see"
        # would treat an unmeasured shape as an absence, which is the one direction
        # this bound must never lend its authority to. The BEHAVIOUR is #12978;
        # what changes here is only what the row is allowed to CLAIM about it.
        "reads_wrong": ("a builder-stage-only `ENV` in a MULTI-STAGE build **as "
                        "ARMED**: nothing here reads stage semantics, so an `ENV` "
                        "in a non-final stage is read as the file's value — "
                        "MEASURED (`docker build` + `docker run` on `FROM alpine "
                        "AS builder` / `ENV FLAG=1` / `FROM alpine` print no such "
                        "variable while this walk returns `{'Dockerfile': 'ON'}`, "
                        "`on: True` with every other bucket empty). Resolving it "
                        "needs the stage GRAPH (`FROM <stage>` INHERITS that "
                        "stage's `ENV`), so a final-stage-only rule would be "
                        "wrong in the other direction; tracked as #12978"),
        "why": ("a Dockerfile `ENV` is literal except `ARG` substitution, whose "
                "values come from the BUILD (`--build-arg`); the values are not in "
                "the file, and no resolver reads them without building the image. "
                "The channel keeps its line reader, this bound, and the false-ARM "
                "bound above it."),
    },
    {
        "channel": "entrypoint",
        "reader": "line reader: shell export",
        "cannot_see": ("shell INDIRECTION — a value computed at run time "
                       "(`export FLAG=$(…)`, a sourced file), a HEREDOC BODY, and any "
                       "CONDITIONAL operand (`[ -n \"$X\" ] && export FLAG=1`, "
                       "`cond || unset FLAG`) — a conditional operand runs only if a "
                       "test this reader cannot evaluate passes, so it is reported "
                       "`indeterminate` and the FILE is held UNMEASURED rather than "
                       "scored either way; a BRANCH — any command on a line that "
                       "opens an `if`/`case`/`for`/`while`/`until` construct, or sits "
                       "inside one, whose test this reader cannot evaluate — and a "
                       "heredoc whose DELIMITER is not knowable "
                       "(`cat <<$D`, `cat <<~`, whose body EXTENT is therefore unknown), "
                       "held the same way; and the `declare`/`typeset`/`readonly` "
                       "spellings of an assignment — `declare -x FLAG=0`, "
                       "`declare FLAG=0` and `readonly FLAG=0` all leave this reader "
                       "with no decision, so an `export` on EITHER side of one decides "
                       "the file: a LATER truthy `export FLAG=1` stands (bash agrees), "
                       "and an EARLIER one stands over a disarming "
                       "`declare -x FLAG=0` — a FALSE ARM, because the `declare` "
                       "ASSIGNS and export status does not change the value (tracked "
                       "as `#12952`; the `export NAME=value` spelling IS read); and a "
                       "CRLF-terminated script, which text-mode reading makes look as "
                       "though its heredocs terminate (`EOF\\r` arrives as `EOF`) — such "
                       "a file cannot EXECUTE at all, so it is declared rather than "
                       "half-converted"),
        "why": ("a shell's value is decided by EXECUTION, not by text, and "
                "ShellCheck checks syntax and never evaluates values — there is no "
                "resolver for this grammar short of running the script. Phase 1 "
                "declares the channel instead of half-converting it."),
    },
)


def _manifest_glob(pattern: str) -> list[Path]:
    """Repo files matching ``pattern``, pruned of virtualenvs/vendored trees."""
    if not pattern.startswith("**/"):
        return [p for p in REPO_ROOT.glob(pattern) if p.is_file()]
    return sorted(p for p in REPO_ROOT.rglob(pattern[3:]) if p.is_file()
                  and not (_DISCOVERY_PRUNE & set(p.relative_to(REPO_ROOT).parts[:-1])))


def discover_deployment_channels() -> dict:
    """The COMPUTED deployment population — and every channel it could not read.

    Returns ``{"files": {posix: channel}, "readers": {channel: reader},
    "unread": [{"path", "channel", "reason"}], "non_env": [{"path", "reason"}],
    "types": {channel: [posix, …]}}``.

    ⛔ The `files` set is what row 1's "every" speaks about, and it is derived from
    the manifests (`_image_build_files`, `_fly_manifests`, `_compose_files`,
    `_entrypoint_scripts`) rather than named. `unread` is the honest other half: a
    discovered manifest carrying a process environment that this module has no
    reader for. It HOLDS the row — `deployment["measured"]` refuses it — because a
    walk that read five channels and silently skipped a sixth publishes "every"
    over a population it did not enumerate.
    """
    files: dict[str, str] = {}
    types: dict[str, list[str]] = {}
    for path in _compose_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        files[rel] = "compose"
        types.setdefault("compose", []).append(rel)
    for path in _image_build_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        files[rel] = "dockerfile"
        types.setdefault("dockerfile", []).append(rel)
    for path in _fly_manifests():
        rel = path.relative_to(REPO_ROOT).as_posix()
        files[rel] = "fly"
        types.setdefault("fly", []).append(rel)
    for path in _entrypoint_scripts():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel not in files:
            files[rel] = "entrypoint"
            types.setdefault("entrypoint", []).append(rel)
    unread: list[dict[str, str]] = []
    for pattern, reason in UNREAD_ENV_CHANNEL_GLOBS:
        for path in _manifest_glob(pattern):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in files or any(entry["path"] == rel for entry in unread):
                continue
            unread.append({"path": rel, "channel": pattern, "reason": reason})
    non_env: list[dict[str, str]] = []
    for pattern, reason in NON_ENV_MANIFEST_GLOBS:
        for path in _manifest_glob(pattern):
            non_env.append({"path": path.relative_to(REPO_ROOT).as_posix(),
                            "reason": reason})
    selected = _compose_files()
    for path in _compose_superseded_files():
        non_env.append({
            "path": path.relative_to(REPO_ROOT).as_posix(),
            "reason": ("superseded compose base — compose selects ONE base file by "
                       f"precedence and chose {selected[0].name!r}, so a deployment "
                       "never reads this one"),
        })
    return {"files": files, "readers": dict(CHANNEL_READERS),
            "unread": sorted(unread, key=lambda entry: entry["path"]),
            "non_env": non_env, "types": types}


def _exec_script_names(text: str, instructions: tuple[str, ...]) -> set[str]:
    """Basenames of the script-looking tokens in a manifest's exec command.

    Handles both Dockerfile forms — exec (`ENTRYPOINT ["/entrypoint.sh"]`) and shell
    (`ENTRYPOINT	/entrypoint.sh --flag`) — by taking every token that names a `.sh`
    file. A non-script form (`CMD ["uvicorn", …]`) yields nothing, which is the honest
    answer: that deployment has no entrypoint SCRIPT, so there is nothing to walk.

    ⛔ This function reads DOCKERFILE instructions only. The compose
    `entrypoint:`/`command:` route is the RESOLVER's (`#12549`): `_compose_channel`
    returns canonical `entrypoints` from `docker compose config`, so the four spellings
    a line reader had to enumerate — and the two it could not
    (`_compose_exec_scripts`' declared bounds) — are no longer this module's problem.
    The two routes stay separate so neither docstring can claim the other's, which is
    the defect that cost a review round.

    ⛔ The instruction match is CASE-INSENSITIVE and accepts a SPACE OR A TAB: Dockerfile
    instruction names are case-insensitive, and `ENTRYPOINT	/entrypoint.sh` is legal.
    """
    names: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        head = stripped.upper()
        for instruction in instructions:
            if (head.startswith(instruction.upper() + " ")
                    or head.startswith(instruction.upper() + "\t")):
                rest = stripped[len(instruction):]
                break
        else:
            continue
        for token in re.split(r'[\s,\[\]"]+', rest):
            token = token.strip("'")
            if token.endswith(".sh"):
                names.add(Path(token).name)
    return names


#: ── Deployment-channel RESOLVERS (`#12549`) ─────────────────────────────────┐
#: ⛔ **Why this block exists.** Five review rounds (`#12016`, `#12474`, `#12549`,
#: `#12858`) each added a SHAPE to the hand-written config readers and each next
#: round found the adjacent one — cross-service last-wins, a flow mapping, a
#: quoted key, a block list. A reader that scans LINES cannot enumerate the shapes
#: of a format; the format's own resolver can, because the shapes are its
#: grammar. So each channel's VALUE is read from the tool that owns the grammar:
#:
#:   compose → `docker compose config --format json`   (anchors, merge keys, flow
#:             style, interpolation, `env_file:`, per-SERVICE scoping)
#:   fly     → `fly config show` when present; else `tomllib` — the stdlib's TOML
#:             1.0 parser — over the resolved `[env]` table
#:
#: The channels with NO resolver keep their line readers and are DECLARED, one row
#: each (`DECLARED_CHANNEL_BOUNDS`): `Dockerfile` (`ENV` is literal except `ARG`
#: substitution, whose values need a build) and `entrypoint.sh` (shell
#: indirection is decided by execution, not by text).
#:
#: ⚠️ **Declared bound of the resolver route itself:** it resolves only what the
#: manifest it is given says. Fly secrets / platform-injected environment are
#: invisible to every offline reader, and a compose OVERRIDE file's merge order is a
#: decision the caller makes (`COMPOSE_BASE_NAMES`), now CHECKED rather than
#: assumed — a discovered override holds the row (`UNREAD_ENV_CHANNEL_GLOBS`).

class _ResolverUnavailable(Exception):
    """The resolver could not be RUN — `UNRESOLVED(<reason>)`, never silence."""


def _resolver_env() -> dict[str, str]:
    """The environment a resolver runs in — see `RESOLVER_ENV_ALLOW`.

    ⛔ `COMPOSE_DISABLE_ENV_FILE=1` is added HERE, not left to the ambient
    environment, so the compose resolver never reads a machine-local `.env` as an
    **interpolation source** (`RESOLVER_ENV_ALLOW` documents the measurement). It is a
    compose key; the other resolvers ignore it. Verified: the `${FLAG:-0}` fixture reads
    `"0"` with it set even when a `.env` beside the manifest sets `FLAG=1`.

    ⚠️ **Residual, and it is a declared bound rather than a closed hole:** a manifest
    that ITSELF declares `env_file: .env` still pulls that file into the resolved
    environment, because then the manifest names it and compose expands it — measured:
    `env_file: [.env]` with a gitignored `.env` setting the flag returns `"1"` and the
    row reads `ON`. That is not the interpolation leak this closes (a file cannot opt
    itself in silently), but "never a machine-local `.env`" would be a false absolute;
    the manifest's own `env_file:` is a shipped declaration and is read as one.
    """
    env = {k: v for k, v in os.environ.items() if k in RESOLVER_ENV_ALLOW}
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    return env


def _run_config_resolver(argv: list[str], *, extra_env: dict[str, str] | None = None) -> dict:
    """Run one config resolver; ``{"ok", "stdout", "stderr", "reason", "argv"}``.

    ⛔ ``extra_env`` is the ONLY way a caller may add to the resolver's environment, and
    it is APPLIED here rather than merely accepted (`#12902` review, P2, MEASURED: the
    body passed `_resolver_env()` only, so a caller that believed it had bound a
    variable got an answer from the scrubbed environment reported as if bound — a
    published cause the run did not measure, at the code layer). It is added to
    `_resolver_env`'s allowlist, never to the ambient environment — the discipline that
    keeps a lane's own exported flag out of a shipped default (`#10996`).

    ⛔ NO CALLER PASSES IT TODAY: the per-key unset probe that used it
    (`_compose_unset_dependent_scopes`) was replaced by `--no-interpolate`
    (`_compose_blank_declarations`). The parameter is kept only because it is applied
    correctly now; delete it with its next reader if that stays true.

    ⛔ **Three-valued by construction.** A resolver that cannot run (no binary, a
    timeout, a non-zero exit) is `ok: False` WITH the reason from its own stderr —
    never "the config is silent". `#12549` defect 1 is what collapsing that into an
    answer costs: a file the walk READ was published as "unreadable", sending a
    reader to chase permissions on a file with none.

    ⛔ The last line of stderr is kept, not the whole of it: `docker compose` writes
    progress chatter before its error, and every earlier failure in this module has
    been blamed on the wrong line of a multi-line message.
    """
    env = _resolver_env()
    if extra_env:
        env.update(extra_env)
    try:
        # Fixed argv, no shell (`shell=False` is the default): nothing here is
        # caller-supplied text, so there is no injection surface to guard.
        proc = subprocess.run(
            argv, cwd=str(REPO_ROOT), env=env, capture_output=True,
            text=True, timeout=RESOLVER_TIMEOUT_S, check=False)
    except FileNotFoundError:
        return {"ok": False, "stdout": "", "stderr": "", "argv": argv,
                "reason": f"`{argv[0]}` is not on PATH — this channel's grammar "
                          "has no resolver on this box"}
    except (OSError, subprocess.SubprocessError) as exc:  # timeout, exec failure
        return {"ok": False, "stdout": "", "stderr": "", "argv": argv,
                "reason": f"`{' '.join(argv)}` could not run "
                          f"({type(exc).__name__}: {exc})"}
    if proc.returncode != 0:
        detail = " ".join(line.strip() for line in proc.stderr.splitlines()
                          if line.strip())[-300:] or "no stderr"
        return {"ok": False, "stdout": proc.stdout, "stderr": proc.stderr,
                "argv": argv,
                "reason": f"`{' '.join(argv)}` exited {proc.returncode}: {detail}"}
    return {"ok": True, "stdout": proc.stdout, "stderr": proc.stderr,
            "argv": argv, "reason": None}


#: `docker compose config`'s "a variable it needed was unset" warning. The VALUE it
#: then writes is a blank string, which is indistinguishable from an explicit `""`
#: in the model — the warning is the only place the distinction survives, which is
#: why it is parsed rather than dropped. (The message is
#: `The "OTHER" variable is not set. Defaulting to a blank string.` — the name is
#: QUOTED in compose's own stderr, so the quotes are part of the pattern.)
#: ⛔ The quotes arrive LOGFMT-ESCAPED in the raw stderr (`msg="The \"OTHER\" variable …"`),
#: so the backslashes are part of the bytes on the wire and an unescaped pattern matched
#: NOTHING — measured, and the silent direction: the interpolation then read as an explicit
#: empty string and the file as a measured `OFF`.
_COMPOSE_UNSET_WARNING = re.compile(
    r'The \\?"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\\?" variable is not set')


def _compose_unset_interpolation(stderr: str) -> set[str]:
    """The names compose defaulted to a blank string, out of its stderr."""
    return {m.group("name") for m in _COMPOSE_UNSET_WARNING.finditer(stderr or "")}


#: `docker compose config --no-interpolate` leaves a declaration's `${…}`/`$VAR` in the
#: model instead of substituting it. ⛔ **MEASURED (`#12549` review, P2): compose's
#: "variable is not set" warning does NOT fire for every interpolation form** —
#: `${MISSING:+1}` resolves to `""` with no warning at all, so a stderr-driven test reads
#: it as a measured `''` and an arming path becomes invisible. The uninterpolated
#: declaration is the resolver's own answer to *"does this key interpolate?"*, which is
#: the question actually being asked.
_COMPOSE_INTERPOLATION = re.compile(
    r"\$\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)[^}]*\}|\$(?P<bare>[A-Za-z_][A-Za-z0-9_]*)")


def _compose_interpolated_names(declaration: str) -> set[str]:
    """The variable names a declaration interpolates."""
    return {m.group("braced") or m.group("bare")
            for m in _COMPOSE_INTERPOLATION.finditer(declaration or "")}


def _compose_blank_scopes(services: dict, flag: str) -> set[str]:
    """The services whose RESOLVED ``flag`` value is the blank string."""
    blank: set[str] = set()
    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        env = service.get("environment") or {}
        if isinstance(env, dict) and env.get(flag) == "":
            blank.add(name)
    return blank


def _compose_blank_declarations(argv: list[str], flag: str) -> dict[str, str] | None:
    """``service -> the UNINTERPOLATED declaration`` of ``flag``; `None` = unknowable.

    Asked only when some service's resolved value is the blank string, because that is
    the one answer interpolation can fake: an explicit `""` and a variable that resolved
    to nothing produce the SAME model. `--no-interpolate` settles both halves of the
    question at once — the per-key attribution (`#12549` review, P2: the stderr warning
    is FILE-level and the blank is PER-KEY) and the interpolation forms compose does not
    warn about (`${MISSING:+1}`). `None` means the resolver could not answer, and the
    caller then holds every blank UNRESOLVED rather than guessing either way.
    """
    run = _run_config_resolver([*argv, "--no-interpolate"])
    if not run["ok"]:
        return None
    try:
        # ⛔ NOT `or "{}"` (`#12902` review, P2, MEASURED): an EMPTY stdout became `{}`,
        # which parsed into `services == {}` and an empty `declarations` — and
        # `_compose_blank_is_interpolated` then answered `False` for a gate whose value
        # the resolver had just failed to produce, publishing a `${MISSING}` gate as a
        # MEASURED `OFF`. That is a false PASS on the blocking axis, and it is the one
        # branch of this helper's announced fail-closed rule that was not applied.
        # An empty stdout is a JSON error, so it now takes the `None` path below.
        model = json.loads(run["stdout"])
    except json.JSONDecodeError:
        return None
    services = (model.get("services") or {}) if isinstance(model, dict) else {}
    # ⛔ And an ANSWER WITH NO MODEL is not an answer: this probe is only asked when the
    # primary model HAD services, so a supplementary model with none contradicts it.
    # `None` holds every blank UNRESOLVED, which is what the docstring promises.
    if not isinstance(services, dict) or not services:
        return None
    declarations: dict[str, str] = {}
    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        env = service.get("environment") or {}
        # ⛔ BOTH SPELLINGS of `environment:` (`#12902` review, P1, MEASURED): the
        # primary model normalises to a MAPPING, but `config --no-interpolate` KEEPS
        # the LIST form the author wrote — `[TORTOISE_EMBED_GATE=${MISSING_VAR}]`.
        # Reading the dict form only left the service absent from `declarations`, and
        # `_compose_blank_is_interpolated` then answered "no `$`" about a declaration it
        # never saw: a gate the resolver could not resolve was published as a MEASURED
        # `OFF` with a fabricated "OVERRIDES an inherited value" — a REGRESSION against
        # `main`, which held these files UNMEASURED, and a false PASS on the blocking
        # axis.
        for entry in ([env] if isinstance(env, dict) else
                      env if isinstance(env, list) else []):
            if isinstance(env, dict):
                key, value = flag, env.get(flag)
            else:
                key, _, value = str(entry).partition("=")
                key = key.strip()
            if key == flag and isinstance(value, str):
                declarations[name] = value
    return declarations


def _compose_blank_is_interpolated(declarations: dict[str, str] | None,
                                  name: str) -> bool:
    """Did this service's blank come from an interpolation (rather than a literal `""`)?

    `declarations is None` (the resolver could not answer) is TRUE on purpose: "cannot
    tell" is held UNRESOLVED, never collapsed into a measured `OFF`.
    """
    if declarations is None:
        return True
    # ⛔ A blank scope with NO declaration read is not a literal — it is UNANSWERED.
    # The blank arrived from a shape this pass did not read (`env_file:` resolves to
    # `environment: null` in the uninterpolated model), and answering `False` turns
    # "I could not read it" into a measured disarm (`#12902` review, P1).
    if name not in declarations:
        return True
    return "$" in (declarations.get(name) or "")


def _compose_blank_reason(declarations: dict[str, str] | None, name: str,
                          unset: set[str]) -> str:
    """The row text for a blank whose blank-ness could not be resolved.

    ⛔ The named variables are the ones THIS declaration interpolates, not the file's
    whole unset set (`#12549` review, P2): a reason that names a variable the key never
    references is the same published-cause-the-run-did-not-measure defect the row
    exists to prevent, one layer in.
    """
    declaration = (declarations or {}).get(name) or ""
    named = sorted(_compose_interpolated_names(declaration) & unset)
    if named:
        return ("compose defaulted an unset interpolation variable "
                f"({', '.join(named)}) to a blank string — the file fixes no value")
    if declaration:
        return (f"the declaration ({declaration!r}) interpolates, and it resolves to a "
                "blank string — the file fixes no determinable value")
    return ("the resolver could not say whether this key's blank is a literal or an "
            "interpolation — the file fixes no determinable value")


def _resolved_script_tokens(value: object) -> set[str]:
    """Basenames of the `.sh` tokens in a RESOLVED `entrypoint:`/`command:` value.

    The resolver hands back the canonical shape (a list of strings, or a string for
    the scalar form), so the token split no longer has to guess which of compose's
    four spellings the author used — that guessing is what the old
    `_compose_exec_scripts` did, and the flow/block-scalar shapes it could not guess
    were declared bounds — now resolved instead.
    """
    items: list[str] = []
    if isinstance(value, str):
        items = re.split(r"[\s]+", value)
    elif isinstance(value, list):
        items = [str(item) for item in value]
    return {Path(token.strip("'\"")).name for token in items
            if isinstance(token, str) and token.strip("'\"").endswith(".sh")}


def _compose_channel(path: Path, flag: str | None, is_truthy) -> dict:
    """Everything the COMPOSE channel says about ``flag``, read PER SERVICE.

    ⛔ `#12549` defect 2: the pre-resolver walk kept ONE decision list per FILE, so
    the last `environment:` entry anywhere in a multi-service document decided the
    whole file — publishing `app: FLAG=1 / worker: FLAG=0` as one `OFF` with a
    compose claim ("OVERRIDES an earlier truthy value") that compose does not make,
    and the SAME facts in the other order as `ON`. Compose defines no override
    relation between two services; the resolver reports one map per service, so the
    verdict is per service and a disagreement is STATED, never coin-flipped.

    ⛔ `#12549` defect 3: a flow mapping (`services: {app: {environment: {FLAG:
    "1"}}}`) is invisible to a line reader (`_assigned_value` needs the key at the
    start of a line, and no scope is pushed for an inline value), so the only
    manifest that arms the gate read as SILENT. The resolver models the document.

    Returns ``{"channel", "resolver", "ok", "reason", "scopes", "verdict",
    "armed", "off", "unresolved", "novalue", "falsy", "outside_runtime",
    "build_refs", "entrypoints", "warnings"}``. The per-service detail lives in
    ``scopes`` and is what a reader needs when the services disagree.

    ⚠️ **Declared bound, MEASURED:** compose COLLAPSES a duplicated `environment:`
    entry inside one service BEFORE the model exists — `[FLAG, FLAG=1]` and
    `[FLAG=1, FLAG]` both resolve to a single value, and the superseded one is not in
    the output. So this reading can report a no-value entry only where it is the
    service's LAST word (where it decides the value); a superseded one has no effect
    on what a deployment gets, and there is nothing for the resolver to report.
    (`--no-normalize` does not restore it: it changes path normalisation, not the
    duplicate collapse.) The old line reader DID report the superseded line, which is
    the reading that let a claim about it leak into the note — see `#12070` item 4.
    """
    primary_argv = ["docker", "compose", "-f", str(path),
                    "config", "--format", "json", "--no-consistency"]
    primary = _run_config_resolver(primary_argv)
    run = primary
    out: dict = {"channel": "compose", "resolver": COMPOSE_RESOLVER,
                 "ok": False, "reason": run["reason"], "scopes": {},
                 "verdict": "UNRESOLVED", "mentioned": False,
                 "armed": [], "off": [], "silent_scopes": [], "unresolved": [],
                 "novalue": [], "falsy": [], "outside_runtime": [],
                 "profiled_not_started": [],
                 "build_refs": [], "entrypoints": [], "warnings": []}
    if not run["ok"]:
        # ⛔ THE RESOLVER ITSELF DECLINED — absent, crashed, timed out or exited
        # non-zero. That is a DIFFERENT fact from "exited 0 and printed something this
        # walk cannot read" (the three branches below), and only this one may be
        # published as a refusal (fresh review of PR #12902, cycle 2, P2: `ok` alone
        # cannot tell "said no" from "said something we could not read").
        out["resolver_refused"] = True
        return out
    # ⛔ An EMPTY stdout is not a model (`#12902` review, P2, MEASURED): with
    # `or "{}"` it parsed into `services == {}` and the file was published as a
    # MEASURED `NOT_ARMED`. An empty project is a legitimate answer, but it is the one
    # that still carries a model (`{"name": …, "services": {}}`), so "printed nothing"
    # and "declares nothing" are distinguishable and must not be collapsed.
    if not (run["stdout"] or "").strip():
        out["reason"] = (f"`{COMPOSE_RESOLVER}` exited 0 but printed no model, so this "
                        "file could not be measured")
        return out
    try:
        model = json.loads(run["stdout"])
    except json.JSONDecodeError as exc:
        out["reason"] = f"`{COMPOSE_RESOLVER}` printed a model this walk cannot read ({exc})"
        return out
    services = (model.get("services") or {}) if isinstance(model, dict) else {}
    if not isinstance(services, dict):
        out["reason"] = (f"`{COMPOSE_RESOLVER}` printed a `services` value this walk "
                        f"cannot read ({type(services).__name__})")
        return out
    if not services:
        # ⛔ An EMPTY project is a RESOLVED, measured answer: `services: {}` declares
        # nothing, so this file arms nothing. It is NOT `UNRESOLVED` — the resolver
        # succeeded and there is nothing to be uncertain about. (A compose file with no
        # `services` key at all is NOT refused by compose: MEASURED, a file holding only
        # `name: x` exits 0 with `{"name": "x", "services": {}}` — so the sentence this
        # replaces ("refused by compose itself") was false, and the empty branch is
        # reachable from an input a build file could spoof. The verdict is still right
        # for a file that genuinely declares no service; the justification is not.)
        #
        # ⚠️ But "declares nothing" must not be said about a file whose EVERY service
        # is profile-gated — that file spells the flag out. The all-profiles pass runs
        # first so `mentioned` / `profiled_not_started` / `warnings` are filled, while
        # the VERDICT stays NOT_ARMED: a default `up` selects no service at all.
        out["ok"] = True
        out["verdict"], out["off"] = "NOT_ARMED", []
        _compose_profiled_scopes(path, flag, is_truthy, primary_services=set(),
                                 out=out)
        return out
    unset = _compose_unset_interpolation(run["stderr"])
    # ⛔ A blank value is the ONE answer interpolation can fake, and the stderr warning
    # is FILE-level while the blank is PER-KEY — so `literal == "" and unset` blamed
    # every blank key in the file (a literal `FLAG: ""` beside an unrelated
    # `OTHER: "${MISSING}"` published "compose defaulted an unset interpolation variable
    # (MISSING) to a blank string" and a MEASURED `OFF` became `UNMEASURED`), AND it
    # missed the forms compose does not warn about (`${MISSING:+1}`). The per-key
    # question is answered by the resolver's own uninterpolated model, and only when a
    # blank exists, so an ordinary file costs no extra spawn. `None` = it could not
    # answer, and then every blank is held UNRESOLVED.
    declarations: dict[str, str] | None = {}
    if _compose_blank_scopes(services, flag):
        declarations = _compose_blank_declarations(primary_argv, flag)
    out["ok"] = True
    out["reason"] = None
    for name, service in services.items():
        service = service if isinstance(service, dict) else {}
        env = service.get("environment") or {}
        scope: dict = {"verdict": "NOT_ARMED", "value": None, "reason": None,
                       "path": f"services.{name}.environment"}
        if flag in env:
            out["mentioned"] = True
        if flag not in env:
            # ⛔ This service's own environment declares NOTHING — it is SILENT, not a
            # contrary reading. ⛔ THE DISTINCTION DECIDES WHETHER THE ROW IS REACHABLE:
            # a multi-service compose file routinely carries a SIDECAR (`falkordb` in
            # this repo's own file) that will never set this flag, and counting a silent
            # sibling as a disagreement would make `deployment["on"]` unreachable on
            # every tree with a sidecar — a DECLARED false hold, the mirror of the false
            # PASS this lane removes. Only an EXPLICIT contrary value (a non-truthy one,
            # or an entry with no value) disagrees with an armed sibling.
            scope["verdict"] = "NOT_ARMED"
            scope["reason"] = "declares no value of its own"
            out["off"].append(name)
            out["silent_scopes"].append(name)
        elif env[flag] is None:
            # ⛔ MEASURED (`#12549`): compose resolves a value-less `environment:`
            # entry to `null`. Two measurements, on this box, and the sentence has to
            # carry BOTH or it is a cause the run did not make (fresh review of PR
            # #12902, cycle 5, P2 — an earlier revision replaced "UNSETS it" with
            # "passes it through, NOT an unset", which is wrong in the ordinary case):
            #   * the deploying host EXPORTS it → compose substitutes the ambient
            #     value (`FLAG=1` in the shell resolves to `"1"`) — a pass-through;
            #   * the deploying host does not → the container is given the variable
            #     with NO value, which REMOVES the image's `ENV` (measured: image
            #     `ENV FLAG=1` + `environment: [FLAG]`, host not exporting → the
            #     container prints nothing for it).
            # Either way the FILE supplies no truthy value, which is why the score is
            # `NOT_ARMED` in both — but the cannot-arm direction is "the file CLEARS an
            # inherited arm", not "the file does nothing".
            scope["verdict"] = "NOT_ARMED"
            scope["reason"] = ("no value in the file — compose passes the ambient "
                               "value through, and CLEARS an inherited one when the "
                               "host supplies none")
            out["novalue"].append(name)
            out["off"].append(name)
        else:
            literal = env[flag] if isinstance(env[flag], str) else str(env[flag])
            scope["value"] = literal
            if literal == "" and _compose_blank_is_interpolated(declarations, name):
                # ⛔ A blank that came from an INTERPOLATION fixes no value: whether the
                # deployment arms the gate depends on a variable the file does not
                # carry. A blank that did NOT interpolate is an explicit `""` — a
                # measured OFF, which the arm below still takes.
                scope["verdict"] = "UNRESOLVED"
                scope["reason"] = _compose_blank_reason(declarations, name, unset)
                out["unresolved"].append(name)
            elif is_truthy(literal):
                scope["verdict"] = "ARMED"
                out["armed"].append(name)
            else:
                scope["verdict"] = "NOT_ARMED"
                scope["reason"] = f"set to a non-truthy value ({literal!r})"
                out["falsy"].append(name)
                out["off"].append(name)
        out["scopes"][name] = scope
        build = service.get("build")
        build = build if isinstance(build, dict) else {}
        dockerfile = build.get("dockerfile")
        if isinstance(dockerfile, str) and dockerfile:
            out["build_refs"].append(Path(dockerfile).as_posix())
        for instruction in ("entrypoint", "command"):
            out["entrypoints"].extend(_resolved_script_tokens(service.get(instruction)))
        # A flag in a scope compose resolves but a process never reads: `build.args`
        # reaches `docker build`, `labels` is metadata. Both are REPORTED, never armed
        # — the same positive-scoping rule the line walker had, now read off the model
        # (so a flow mapping cannot hide one either).
        args = build.get("args") or {}
        if isinstance(args, dict) and flag in args:
            out["mentioned"] = True
            out["outside_runtime"].append(
                f"{path.name}: services.{name}.build.args.{flag} (build-time build arg)")
        labels = service.get("labels") or {}
        label_keys = (set(labels) if isinstance(labels, dict)
                      else {str(item).split("=", 1)[0] for item in labels}
                      if isinstance(labels, list) else set())
        if flag in label_keys:
            out["mentioned"] = True
            out["outside_runtime"].append(
                f"{path.name}: services.{name}.labels.{flag} "
                "(not a runtime environment scope: labels)")
    if out["unresolved"]:
        out["verdict"] = "UNRESOLVED"
        out["reason"] = "; ".join(
            f"{svc}: {out['scopes'][svc]['reason']}" for svc in out["unresolved"])
    elif out["armed"] and (out["falsy"] or out["novalue"]):
        # ⛔ A DISAGREEMENT needs an EXPLICIT contrary value — see the silent-scope arm
        # above. `app=FLAG:1 / worker=FLAG:0` is the shape the brief names; `app=FLAG:1`
        # beside a sidecar that sets nothing is simply an armed file.
        out["verdict"] = "DISAGREE"
        out["reason"] = ", ".join(
            f"{svc}={out['scopes'][svc]['verdict']}" for svc in sorted(out["scopes"]))
    elif out["armed"]:
        out["verdict"] = "ARMED"
    else:
        out["verdict"] = "NOT_ARMED"
    _compose_profiled_scopes(path, flag, is_truthy, primary_services=set(services),
                             out=out)
    return out


def _compose_profiled_scopes(path: Path, flag: str, is_truthy, *, primary_services,
                             out: dict) -> None:
    """Read the ALL-PROFILES set and let it only DISARM or report — never arm.

    See `COMPOSE_RESOLVER_ALL_PROFILES` for why TWO resolves exist. A service that is
    not in the DEFAULT set is not started by a plain `docker compose up`, so:

      * a truthy value in one is REPORTED (`profiled_not_started`) and does NOT arm the
        file — the fail-open a single `--profile '*'` resolve introduced;
      * a non-truthy or value-less entry in one BLOCKS an arm, because a deployment
        that DOES enable that profile runs with the gate off (the case where the same
        file also arms elsewhere must read as a disagreement, not as an arm);
      * a supplementary resolve that REFUSES is a WARNING, not `UNRESOLVED` for the
        file — the default set is a real measurement and discarding it would be a
        false HOLD.

    Runs AFTER the verdict reduction on purpose: it can only add to the blocking
    buckets, so it must re-derive the verdict when it does.
    """
    supp_argv = ["docker", "compose", "--profile", "*", "-f", str(path),
                 "config", "--format", "json", "--no-consistency"]
    supp = _run_config_resolver(supp_argv)
    if not supp["ok"]:
        out["warnings"].append(
            f"`{COMPOSE_RESOLVER_ALL_PROFILES}` refused ({supp['reason']}), so services "
            "behind a `profiles:` entry were NOT read — the verdict above is from the "
            "DEFAULT service set only, and a disarm inside a profile-gated service "
            "would be invisible here")
        return
    try:
        # ⛔ NOT `or "{}"` (`#12902` review, P2, MEASURED): a model-less success made
        # `services == {}`, so the loop below did nothing and NO warning was emitted —
        # and because this pass exists only to BLOCK an arm, skipping it silently
        # published `ARMED` over a deployment whose profile-gated service runs the gate
        # off. A FALSE ARM, and the refuse/non-JSON arms already warn; this one did not.
        model = json.loads(supp["stdout"])
    except json.JSONDecodeError:
        out["warnings"].append(
            f"`{COMPOSE_RESOLVER_ALL_PROFILES}` printed a model this walk cannot read, "
            "so profile-gated services were NOT read")
        return
    services = (model.get("services") or {}) if isinstance(model, dict) else {}
    # ⛔ An answer with NO MODEL is not an answer here either: the default-set resolve
    # produced services, so a supplementary model with none contradicts the file, and
    # this pass may only BLOCK — it must never be skipped into an arm.
    # ⛔ NOT `or not services` alone (`#12902` review, P2, MEASURED): this pass is ALSO
    # called for an EMPTY project (the `if not services:` arm above routes it here with
    # `primary_services=set()`), and `services: {}` is a RESOLVED, measured answer — so a
    # bare emptiness test published *"answered with NO model"* about a resolve that DID
    # answer, a cause the run did not measure. `primary_services` is the caller's own
    # signal that the default-set resolve produced services, which is what makes an
    # empty reply a CONTRADICTION rather than an answer.
    if not isinstance(services, dict) or (not services and primary_services):
        out["warnings"].append(
            f"`{COMPOSE_RESOLVER_ALL_PROFILES}` answered with NO model, so "
            "profile-gated services were NOT read")
        return
    # ⛔ THE MIRROR of the primary arm, and it was the part this pass never asked: a
    # `FLAG: "${MISSING}"` inside a `profiles:`-gated service resolves to a blank, and
    # the pass published it as `set to a non-truthy value ('')` — a DISARM claim about a
    # value the resolver had just told it it could not resolve. The supplementary
    # resolve carries its OWN stderr and its OWN uninterpolated model, because a
    # profiled service's interpolation is only attempted when the profile is on.
    supp_unset = _compose_unset_interpolation(supp["stderr"])
    supp_declarations: dict[str, str] | None = {}
    if _compose_blank_scopes(services, flag):
        supp_declarations = _compose_blank_declarations(supp_argv, flag)
    blocked = False
    for name, service in services.items():
        if name in primary_services:
            continue          # already decided from the default set
        service = service if isinstance(service, dict) else {}
        env = service.get("environment") or {}
        profiles = service.get("profiles") or []
        where = f"{path.name}: services.{name}"
        scope = out["scopes"].get(name)
        if not isinstance(scope, dict):
            scope = {"verdict": "NOT_ARMED", "value": None, "reason": None,
                     "path": f"services.{name}.environment"}
            out["scopes"][name] = scope
        scope["profiles"] = list(profiles)
        if flag not in env:
            continue          # silent sibling: not a contrary reading either way
        out["mentioned"] = True
        if env[flag] is not None and is_truthy(env[flag]):
            # ⛔ REPORTED, NEVER ARMED: a default `up` does not start this service.
            scope["value"] = env[flag] if isinstance(env[flag], str) else str(env[flag])
            scope["verdict"] = "NOT_STARTED"
            scope["reason"] = ("declared in a PROFILE-GATED service (profiles: "
                               f"{list(profiles)}), which a default `docker compose "
                               "up` does not start")
            out["profiled_not_started"].append(name)
            out["warnings"].append(
                f"{where}.{flag} = {scope['value']!r} is declared in a profile-gated "
                f"service (profiles: {list(profiles)}) that a default `docker compose "
                "up` does NOT start — reported, does not arm this file")
            continue
        blocked = True
        if env[flag] is None:
            scope["verdict"] = "NOT_ARMED"
            scope["reason"] = ("no value in the file, in a profile-gated service "
                               f"(profiles: {list(profiles)})")
            out["novalue"].append(name)
            out["off"].append(name)
        else:
            literal = env[flag] if isinstance(env[flag], str) else str(env[flag])
            scope["value"] = literal
            if literal == "" and _compose_blank_is_interpolated(
                    supp_declarations, name):
                # ⛔ Fail CLOSED and fail HONEST: an unresolvable value inside a
                # profile-gated service blocks an arm (a deployment that enables the
                # profile runs with whatever that value is) and is named as unresolved
                # rather than called a `''` disarm.
                scope["verdict"] = "UNRESOLVED"
                scope["reason"] = _compose_blank_reason(
                    supp_declarations, name, supp_unset)
                out["unresolved"].append(name)
                continue
            scope["verdict"] = "NOT_ARMED"
            scope["reason"] = (f"set to a non-truthy value ({literal!r}) in a "
                               f"profile-gated service (profiles: {list(profiles)})")
            out["falsy"].append(name)
            out["off"].append(name)
    # Re-derive: the supplementary pass may only have ADDED blocking declarations.
    if out["unresolved"]:
        out["verdict"] = "UNRESOLVED"
        out["reason"] = "; ".join(
            f"{svc}: {out['scopes'][svc]['reason']}" for svc in out["unresolved"])
        return
    if blocked and out["armed"] and out["verdict"] in ("ARMED", "NOT_ARMED"):
        out["verdict"] = "DISAGREE"
        out["reason"] = ", ".join(
            f"{svc}={out['scopes'][svc]['verdict']}" for svc in sorted(out["scopes"]))


def _toml_env_value(text: str, flag: str) -> tuple[str, object]:
    """``(how, value)`` for ``flag`` in a TOML document's ``[env]`` table.

    ``how`` is ``"absent"``, ``"env"`` (the runtime table) or ``"outside"`` (a table
    a deployed process never reads — `[build.args]`, `[deploy]`, …), and it is what
    keeps the reading honest in both directions: an `[env]` key arms, a
    `[build.args]` key is REPORTED as build-time, and a flag nowhere is absent.

    ⛔ The grammar owner is `tomllib` (TOML 1.0), not a table-scoped regex: the regex
    that used to live here (`_toml_table_lines`) could not see a QUOTED key, a
    DOTTED key (`env.FLAG = "1"`), an INLINE table, a multi-line string or a `[env]`
    written after `[[services]]`. Those are shapes of the format, not corner cases
    — the same lesson the five compose rounds taught, one format over.
    """
    try:
        parsed = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        raise _ResolverUnavailable(
            f"the TOML grammar rejected this manifest ({exc})") from exc
    env = parsed.get(TOML_RUNTIME_ENV_TABLE)
    if isinstance(env, dict) and flag in env:
        return "env", env[flag]

    def _find(body: object, path: str) -> tuple[str, object] | None:
        """The first DOTTED path under ``body`` that holds ``flag``.

        ⛔ NESTED tables matter here and a text reader cannot do this correctly: this
        repo's own `fly.toml` puts the flag-shaped keys under `[build.args]`, which
        `tomllib` hands back as `parsed["build"]["args"]` — a one-level scan reads the
        `[build]` table, does not find the flag directly under it, and reports the
        assignment as ABSENT rather than as build-time. Both directions of that error
        matter, so the search is over the whole document.
        """
        if not isinstance(body, dict):
            return None
        if flag in body:
            return path, body[flag]
        for key, value in body.items():
            if isinstance(value, dict):
                found = _find(value, f"{path}.{key}" if path else key)
                if found:
                    return found
        return None

    for table, body in parsed.items():
        if table == TOML_RUNTIME_ENV_TABLE:
            continue
        found = _find(body, table)
        if found:
            return f"outside:{found[0]}", found[1]
    return "absent", None


def _fly_channel(path: Path, flag: str, is_truthy) -> dict:
    """Everything the FLY channel says about ``flag``, out of the resolved ``[env]``.

    ⛔ Two resolvers, in this order, and the one that ANSWERED is published:

    1. **`fly config show`** — the platform's own resolution of the manifest (what
       `fly deploy` reads). Report-only, no auth, reads the local file.
    2. **`tomllib`** — the stdlib TOML 1.0 parser, over the `[env]` table. This is not
       a fallback to the hand-written reader this lane deletes: it is the GRAMMAR
       OWNER for the format. ⚠️ MEASURED on the box this lane ran on: `fly` is not
       installed at all (`command -v fly flyctl` → nothing), so a channel that could
       only be read through it would report `UNRESOLVED` on every lane box — an
       instrument that measures its own PATH, not the deployment.

    ⚠️ Declared bound, and no resolver closes it: variables Fly injects at RUN time
    (secrets, `[[vm]]`-derived values) are invisible to any offline reader.
    """
    out: dict = {"channel": "fly", "resolver": FLY_RESOLVER, "ok": False,
                 "reason": None, "scopes": {}, "verdict": "UNRESOLVED",
                 "mentioned": False, "armed": [], "off": [], "unresolved": [],
                 "novalue": [], "falsy": [], "outside_runtime": [],
                 "build_refs": [], "entrypoints": [], "warnings": []}
    # ⛔ `--local --toml -c <path>`: resolve THIS file, offline, in the format the
    # trust check below actually verifies — see `FLY_RESOLVER`. A bare `fly config
    # show` fetches from the Fly service and resolves flyctl's default `fly.toml`,
    # which is neither this file nor a TOML document.
    platform = _run_config_resolver(["fly", "config", "show", "--local", "--toml",
                                     "-c", str(path)])
    text: str | None = None
    if platform["ok"] and platform["stdout"].strip():
        try:
            # ⛔ VERIFIED BEFORE TRUSTED: the platform resolver's output is only usable
            # if it is the TOML it claims to be. A banner, a JSON rendering or a version
            # that changes the format must fall through to the grammar owner on the FILE
            # — the other choice publishes `UNRESOLVED` on a box where the channel is
            # perfectly readable, i.e. an instrument that measures its own wiring.
            tomllib.loads(platform["stdout"])
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            out["resolver"] = TOML_RESOLVER
            out["warnings"].append(
                f"{FLY_RESOLVER} answered but its output is not TOML ({exc}) — read the "
                f"file with {TOML_RESOLVER} instead")
            platform = {"ok": False, "reason": "output not TOML"}
        else:
            out["resolver"] = FLY_RESOLVER
            text = platform["stdout"]
    if text is None:
        # The platform resolver did not answer. That is NOT `UNRESOLVED`: the TOML
        # grammar owner still reads the file, and saying which one answered is how a
        # reader knows the difference.
        out["resolver"] = TOML_RESOLVER
        out["warnings"].append(
            f"{FLY_RESOLVER} did not answer ({platform['reason']}) — read by {TOML_RESOLVER}")
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            out["reason"] = f"the manifest could not be read ({type(exc).__name__}: {exc})"
            return out
    try:
        how, value = _toml_env_value(text, flag)
    except _ResolverUnavailable as exc:
        out["reason"] = str(exc)
        return out
    out["ok"] = True
    out["mentioned"] = how != "absent"
    if how == "env":
        literal = value if isinstance(value, str) else str(value)
        out["scopes"][TOML_RUNTIME_ENV_TABLE] = {
            "verdict": "ARMED" if is_truthy(literal) else "NOT_ARMED",
            "value": literal, "reason": None,
            "path": f"[{TOML_RUNTIME_ENV_TABLE}]"}
        if is_truthy(literal):
            out["verdict"], out["armed"] = "ARMED", [TOML_RUNTIME_ENV_TABLE]
        else:
            # ⛔ A non-truthy `[env]` value is the DISARMING direction, reported exactly as
            # the compose one is: it OVERRIDES an image `ENV`, so calling the file merely
            # "silent" would steer a reader toward "armed".
            out["scopes"][TOML_RUNTIME_ENV_TABLE]["reason"] = (
                f"set to a non-truthy value ({literal!r})")
            out["verdict"], out["falsy"], out["off"] = (
                "NOT_ARMED", [TOML_RUNTIME_ENV_TABLE], [TOML_RUNTIME_ENV_TABLE])
    elif how.startswith("outside:"):
        table = how.split(":", 1)[1]
        out["verdict"], out["off"] = "NOT_ARMED", [TOML_RUNTIME_ENV_TABLE]
        out["outside_runtime"].append(
            f"{path.name}: [{table}] {flag} (a deployed process never reads this table)")
    else:
        out["verdict"], out["off"] = "NOT_ARMED", [TOML_RUNTIME_ENV_TABLE]
    return out


def _entrypoint_scripts() -> list[Path]:
    """The container entrypoint SCRIPTS this tree's deployment manifests run.

    ⛔ DISCOVERED from the manifests that execute them (#12022): every
    `Dockerfile*`'s `ENTRYPOINT`/`CMD`, plus a compose file's `entrypoint:` /
    `command:` override. The script is resolved by BASENAME against the repo root
    — the image path (`/entrypoint.sh`) is not a repo path — and only when the
    file exists, so a manifest naming a script this tree does not ship reports
    nothing rather than inventing a file.

    ⚠️ Declared bound: a script copied from a SUBDIRECTORY, or renamed between
    `COPY` and `ENTRYPOINT`, resolves to nothing.
    """
    names: set[str] = set()
    for manifest in _image_build_files():
        try:
            names |= _exec_script_names(
                manifest.read_text(encoding="utf-8", errors="ignore"),
                _EXEC_INSTRUCTIONS)
        except OSError:
            continue
    for manifest in _compose_files():
        # ⛔ The RESOLVED model, not the file's text (`#12549`): a flow mapping
        # (`services: {t: {entrypoint: [/entrypoint.sh]}}`), a block scalar and a
        # block list are three spellings the old line reader had to enumerate — and
        # the first two were declared bounds. The resolver canonicalises all of them.
        channel = _compose_channel(manifest, None, lambda _v: False)
        for value in channel.get("entrypoints") or ():
            names.add(value)
    return sorted(p for p in (REPO_ROOT / name for name in sorted(names)) if p.is_file())


def _compose_build_refs() -> dict[str, list[str]]:
    """``{compose file: [image build file, …]}`` — read from the RESOLVED model.

    MEASURED, not assumed (#12070 item 3): the notes used to qualify a per-file
    reading with *"a compose file that builds from an armed image build file
    INHERITS that image's `ENV`"* while nothing read the `build:` stanza. It is read
    now, and since `#12549` it is read from the channel's own resolver rather than a
    `dockerfile|build:` regex — the regex missed every spelling the resolver
    canonicalises, and worse, it read a SCALAR `build: <path>` as a dockerfile when
    compose defines that scalar as the BUILD CONTEXT.

    ⛔ EVERY reference is kept (fresh review of PR #12474, P3): a compose file is
    multi-service, so one image per file presented a PARTIAL set as "the edge set".
    A reference that names no file in this tree is dropped — an unresolvable
    reference is not an edge.
    """
    refs: dict[str, list[str]] = {}
    for manifest in _compose_files():
        channel = _compose_channel(manifest, None, lambda _v: False)
        found: list[str] = []
        for value in channel.get("build_refs") or ():
            candidate = REPO_ROOT / value
            resolved: str | None = None
            if candidate.is_file() and candidate.name.startswith("Dockerfile"):
                resolved = Path(value).as_posix()
            else:
                named = [p for p in _image_build_files() if p.name == Path(value).name]
                if named:
                    resolved = named[0].relative_to(REPO_ROOT).as_posix()
            if resolved and resolved not in found:
                found.append(resolved)
        if found:
            refs[manifest.relative_to(REPO_ROOT).as_posix()] = found
    return refs


#: The shell words that put an assignment INTO a child process's environment. A
#: bare `FLAG=1` in a shell script is a shell variable, not an environment entry —
#: `export FLAG=1` or a later bare `export FLAG` is what the executed process sees.
#: ⛔ ONE argument of an `export` command, in either spelling: `NAME` or `NAME=word`.
#: The `=` tail is deliberately not parsed — only the NAME is what the walk needs, so a
#: quoted value containing spaces cannot truncate the name.
_SHELL_EXPORT_ARG = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:=|$)")
#: One `NAME=value` pair on a multi-key Dockerfile `ENV` line. The value is quoted-or-run.
_DOCKERFILE_ENV_PAIR = re.compile(
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)="
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s]*)")
_SHELL_ASSIGN = re.compile(r"^\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)=")
#: ⛔ REMOVED: the single-cluster `_SHELL_ALLEXPORT` / `_SHELL_ALLEXPORT_OFF` matchers are
#: GONE. `_shell_set_allexport` reads every cluster, the long `-o allexport` form and a
#: trailing operator, so a second matcher could only disagree with it on a line carrying
#: several commands (`set -a; set +a;`), which is the shape `_shell_commands` now splits.
#: A `set` line and its arguments, up to a command separator. ⛔ The SEPARATOR TERMINATES
#: the command rather than anchoring the match: `set +a;` runs `set +a` and then ends, so
#: an end-anchored matcher read it as "no `set` at all", the allexport state stayed armed,
#: and an entrypoint that DISARMS the gate published `gate enabled by default: True` — a
#: FALSE ARM (fresh review of #12902, P1).
#: ⛔ ONLY `;`, `&&` and `||` terminate: `set -a &` and `set -a|cat` run in a SUBSHELL, so
#: the parent's allexport is untouched — accepting them here armed the parent's state from
#: a command bash never runs there (measured: `bash -c 'set -a & wait; FLAG=1; env'` prints
#: no FLAG. ⚠️ The earlier citation of this line was `bash -c 'set -a &; env'`, which bash
#: REJECTS — `syntax error near unexpected token ';'`, rc=2 — so it measured nothing;
#: corrected by the fresh review of `#12902`, P2).
_SHELL_SET = re.compile(r"^\s*set\s+(?P<args>[^;&|]*?)\s*(?:(?:;|&&|\|\|).*)?$")
#: A shell command SEPARATOR glued to a value (`FLAG=1;`, `FLAG="1"&&`).
#: ⛔ `&` and a lone `|` are NOT in this set: bash runs `export FLAG=1&` and `…=1|cat` in
#: a SUBSHELL, so the parent environment never receives the assignment. Stripping `&`
#: published a value the process does not have — a false ARM (measured: `bash -c 'export
#: FLAG=1& wait; env'` has no FLAG, while `…=1;` and `…=1&& true` do).
_SHELL_OPERATOR_TAIL = re.compile(r"(?:;|&&|\|\|)+$")


def _shell_set_allexport(line: str) -> bool | None:
    """Does this LINE leave allexport ON (True) / OFF (False), or say nothing (None)?

    ⛔ The LINE may carry SEVERAL parent-shell commands, and the LAST one wins:
    `set -a; set +a;` leaves the mode OFF, and answering from the FIRST command
    published an ARM bash has already ended (`bash -c 'set -a; set +a; FLAG=1; env'`
    has no FLAG). A `&` / lone `|` boundary contributes nothing — that command runs in a
    SUBSHELL, so it never reaches this shell's state (`_shell_commands`).
    """
    answer: bool | None = None
    # ⛔ Every CONSUMER already splits the line and skips its conditional operands before
    # calling this (`_shell_export_states` — a conditional `set -a` may not have run, so it
    # is reported indeterminate and the file held), so `line` here is always ONE
    # unconditional command. A `conditional` guard inside this loop would be unreachable
    # code with no falsifier — the fifth review measured exactly that: deleting it left
    # the suite byte-identical, because the path cannot be taken.
    for command, _conditional in _shell_commands(line):
        change = _shell_set_cluster_allexport(command)
        if change is not None:
            answer = change
    return answer


def _shell_set_cluster_allexport(line: str) -> bool | None:
    """One simple command: does it turn allexport ON (True) / OFF (False) / say nothing?

    ⛔ **EVERY option cluster on the line**, because bash accepts more than one: `set -eu
    -a` arms allexport, and a single-cluster matcher does not see it — so an entrypoint
    that DOES arm the flag read `NOT_ARMED` and the row held over a deployment that is
    armed (measured: walker `OFF` while `bash -c 'set -eu -a; FLAG=1; env'` has `FLAG=1`).
    Conservative direction, so not a false PASS — but still a reading this walk published
    without measuring, which is `#12549` defect 1 one layer in (fresh review of `#12902`,
    P2). A later cluster wins, exactly as in bash.

    ⛔ **``--`` TERMINATES OPTION PROCESSING, and ``-o``/``+o`` take the NEXT WORD as the
    option NAME.** Both were unread, and both were a FALSE ARM — the direction that
    reaches row 1's ``MET``: ``set +o allexport`` (the long-form DISARM, the spelling a
    save/restore idiom writes) left the state untouched so an entrypoint that turns the
    gate OFF published ``gate enabled by default: True``; and ``set -- -a`` (POSITIONAL
    parameters, an option to nothing) was read as ARMING, because ``-a`` after ``--`` is
    still a bare ``-``-prefixed word. Measured against ``bash``: after ``set +o
    allexport`` the assignment is absent from the process env, and after ``set -- -a`` it
    is absent too — while the walker said ``ON`` for both (fresh review of `#12902`, P1).

    The long form is resolved by the option NAME the ``o`` consumes, never by the rest of
    its own cluster: measured, ``set -oallexport`` ARMS (via the ``a``) and then errors on
    ``-l``, while ``set -eo allexport`` arms through the trailing ``o``. ``set -o
    noallexport`` is NOT a disarm — ``bash`` rejects it as an invalid option name — so only
    the NAME ``allexport`` is read, and the NAME is unquoted (`set -o "allexport"` arms in
    bash too). ⛔ DECLARED BOUND: ``set -oe allexport`` (a flag AFTER the ``o`` in the same
    cluster) is NOT read — the next word is consumed only when ``o`` ENDS its cluster, so
    that spelling is a false HOLD (the arm is missed, never invented).
    """
    match = _SHELL_SET.match(line)
    if not match:
        return None
    answer: bool | None = None
    words = _shell_words(match.group("args"))
    index = 0
    while index < len(words):
        word = words[index]
        # ⛔ `set -- …` ends option processing: everything after it is a POSITIONAL
        # parameter, so `set -- -a` arms nothing (measured: `bash` leaves the assignment
        # out of the environment).
        if word == "--":
            break
        # `-`/`+` alone, or a word that is not an option cluster, says nothing about `a`.
        if len(word) >= 2 and word[0] in "-+":
            sign_on = word[0] == "-"
            cluster = word[1:]
            for position, char in enumerate(cluster):
                if char == "a":
                    answer = sign_on
                elif (char == "o" and position == len(cluster) - 1
                      and index + 1 < len(words)):
                    # The long spelling of the SAME option: `-o allexport` arms, `+o
                    # allexport` disarms. ⛔ `o` takes the NEXT WORD **only when it ENDS
                    # its own word** — measured: `set -oallexport` does NOT take the rest
                    # as a name (it arms via the `a` and then errors on `-l`), while `set
                    # -o allexport` does; and `set -oerrexit -o allexport` arms through
                    # the SECOND `-o`, so the first `o` must not swallow it. The quoted
                    # NAME arms too: `set -o "allexport"` (measured).
                    index += 1
                    if words[index].strip("'\"") == "allexport":
                        answer = sign_on
        index += 1
    return answer

#: `unset NAME`, `unset -v NAME`, the multi-name form, and an OPTION CLUSTER. `unset` is
#: a shell BUILTIN, so it is matched CASE-SENSITIVELY — `UNSET` is a different
#: (nonexistent) command, unlike the Dockerfile instructions, which are case-insensitive.
_SHELL_UNSET = re.compile(
    r"^\s*unset[ \t]+(?P<opts>(?:-[a-zA-Z]+[ \t]+)*)(?P<names>[^#]*?)\s*(?:#.*)?$")


def _shell_unset_target(line: str, flag: str) -> str | None:
    """What does this `unset` do to ``flag``?  ``value`` / ``other`` / ``unknown`` / None.

    ⛔ A shell `unset FLAG` is the shell channel's DISARMING direction, and it matched
    NOTHING here: it is not an assignment (`_assigned_value` returns `None` for it), so
    it fell through every bucket and vanished, leaving an earlier `export FLAG=1`
    standing — `export FLAG=1` then `unset FLAG` read the file `ON`. The compose
    value-less spelling has been reported since this PR's compose reader landed; the
    shell channel, which this PR ADDS, did not (fresh review of PR #12474, P2).

    ``None`` = not an `unset` at all. ``other`` = an `unset` that does not remove THIS
    variable, so it must not disarm — which is why the OPTION CLUSTER is consumed rather
    than read as a name (`-f` unsets a FUNCTION and `-n` a NAMEREF; neither removes a
    variable binding, and reading `-f` as a name made `unset -f FLAG` disappear the arm,
    the fail-CLOSED direction). ``unknown`` = a COMPUTED name (`unset "$FLAG"`) that
    this walk cannot resolve: unknown, never silently "no unset" — the same doctrine
    `_resolved_assignment` applies to an assignment (fresh review of PR #12474, P3).
    """
    match = _SHELL_UNSET.match(line)
    if not match:
        return None
    # ⛔ Split on shell OPERATORS as well as whitespace: `unset FLAG;` / `unset FLAG|cmd`
    # glue the operator to the last name, so a whitespace-only split produced the single
    # word `FLAG;`, matched nothing, and left an earlier `export` standing — fail-OPEN on a
    # spelling shell scripts really use, and inconsistent with the SPACED ` ;` which read
    # correctly (fresh review of PR #12474, P3, measured).
    names = [word for word in re.split(r"[ \t;&|()<>]+", match.group("names")) if word]
    if not names:
        return None
    if re.search(r"-[a-zA-Z]*[fn]", match.group("opts") or ""):
        return "other"
    if any(word.strip("'\"") == flag for word in names):
        return "value"
    if any("$" in word for word in names):
        return "unknown"
    return "other"


def _shell_words(text: str) -> list[str]:
    """Split a shell command's argument text into WORDS the way the shell does.

    Quotes and backslashes are honoured, so a value containing spaces stays inside its
    word (`FLAG="a b"` is ONE word) and a trailing `#` comment ends the list. Only the
    NAME half of each word is ever read, so the tokenizer does not need a full shell
    grammar — but it does need to know where a word ends, which a regex cannot.
    """
    words: list[str] = []
    word: list[str] = []
    quote: str | None = None
    escaped = False
    for char in text:
        if escaped:
            word.append(char)
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            word.append(char)
            continue
        if char in "\"'":
            quote = char
            word.append(char)
            continue
        if char in " \t":
            if word:
                words.append("".join(word))
                word = []
            continue
        if char == "#" and not word:
            break                      # a trailing comment ends the argument list
        word.append(char)
    if word:
        words.append("".join(word))
    return words


def _shell_export_args(
        line: str) -> tuple[list[str], set[str], str, dict[str, str]] | None:
    """``(names, names that carry a value, option cluster)`` for an `export` line.

    ⛔ `export` is a shell BUILTIN, so it is matched CASE-SENSITIVELY — `EXPORT FLAG=1`
    is a different (nonexistent) command, unlike the Dockerfile instructions, which are
    case-insensitive. Both argument spellings are read: the shell exports `NAME=value`
    exactly as it exports a bare `NAME`, and `export A=1 B` exports both — the
    ``names that carry a value`` half is what separates those two, because a BARE
    `export NAME` publishes the value the shell variable already holds.

    ⛔ The OPTIONS are returned, not discarded, because two of them invert the line:
    `export -n NAME` REMOVES the export attribute (bash), and `export -f NAME` exports
    a FUNCTION — whose name is in the same namespace question but is not a variable
    this walk scores. Treating either as a plain arm is a false arm.
    """
    stripped = line.strip()
    if not re.match(r"^export[ \t]", stripped):
        return None
    options = ""
    names: list[str] = []
    assigned: set[str] = set()
    #: Every `NAME=value` word on this line, BY NAME. ⛔ The VALUE matters, not only the
    #: fact of the assignment: `export OTHER=1 FLAG=0` assigns `FLAG` at position 1, and
    #: a value read only at position 0 was dropped — so the line looked like an export
    #: of a name with no value, appended no decision, and the earlier truthy line stood
    #: (`export FLAG=1` then `export OTHER=1 FLAG=0` published `ON` while bash runs `0`;
    #: measured, fresh review of `#12902`, P1).
    values: dict[str, str] = {}
    for word in _shell_words(stripped[len("export"):]):
        if word.startswith("-") and not names:
            options += word.lstrip("-")
            continue
        # ⛔ QUOTES ARE PART OF THE SPELLING: `export -n "FLAG"`, `export "FLAG=1"` and
        # `unset "FLAG"` are legal shell, and a matcher that required a bare name put the
        # first and the last in NO bucket at all — so the export attribute was never
        # revoked and a later plain assignment published a FALSE ARM (fresh review, P1).
        bare = word.strip("'\"")
        match = _SHELL_EXPORT_ARG.match(bare)
        if match:
            name = match.group("name")
            names.append(name)
            if bare[len(name):len(name) + 1] == "=":
                assigned.add(name)
                # ⛔ The PUBLISHED value needs the same normalisation `_assigned_value`
                # applies. `export FLAG=1;` kept the glued `;` HERE (that fix landed on
                # the assignment path only), so a later bare `export FLAG` republished
                # `1;` — not truthy — and the run stated an override that does not exist:
                # a false hold carrying a FALSE CAUSE in the string the row prints.
                published = _SHELL_OPERATOR_TAIL.sub("", bare[len(name) + 1:])
                values[name] = published.strip("'\"")
    return names, assigned, options, values


def _shell_unset_values(line: str) -> set[str]:
    """The VARIABLE names an `unset` line removes; `-f`/`-n` name another namespace."""
    match = _SHELL_UNSET.match(line)
    if not match:
        return set()
    options = match.group("opts") or ""
    if "f" in options or "n" in options:
        return set()
    # ⛔ Split on shell OPERATORS as well as whitespace, exactly as `_shell_unset_target`
    # does: `unset FLAG;` / `unset FLAG|cmd` glue the operator to the last name, and a
    # whitespace-only split then fails to revoke the export attribute — which leaves a
    # LATER plain assignment reading as a decision, i.e. the false ARM again (measured on
    # the `;` spelling, which shell scripts really use).
    # ⛔ The QUOTED target (`unset "FLAG"`, `unset 'FLAG'`) is the same `unset`, and a
    # bare-identifier filter dropped it while `_shell_unset_target` — the OTHER reader of
    # the same grammar — stripped the quotes and scored the disarm. Two readers that
    # disagree published `on: True` beside a `unset_declarations` entry for the same line:
    # a false ARM stated and contradicted in one string (fresh review, P1). Quotes are
    # stripped here, and a COMPUTED name (`unset "$FLAG"`) is left alone on purpose — it
    # is not a literal, and the loop's own `unknown` arm holds the file for it.
    return {word.strip("'\"")
            for word in re.split(r"[ \t;&|()<>]+", match.group("names") or "")
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", word.strip("'\""))}


#: ⛔ `<<` introduces a HEREDOC (`<<-` allows tab-indented terminators); `<<<` is a
#: HERESTRING and introduces no body, so BOTH sides are guarded — `(?!<)` alone still
#: matched the last two characters of `<<<`, read the herestring's word as a delimiter,
#: and swallowed every line up to a terminator that never comes (measured on
#: `done <<< "$uri"`, this repo's own entrypoint idiom). The operator is matched on a
#: QUOTE-MASKED copy of the line, so a `<<` inside a quoted word is not an operator.
_SHELL_HEREDOC_OP = re.compile(r"(?<!<)<<(-?)(?!<)")


def _shell_mask_quoted(line: str) -> str:
    """``line`` with every QUOTED span (and its escapes) blanked to spaces.

    Offsets are preserved so a match on the mask can be read from the original. Used to
    find shell OPERATORS without matching one that sits inside a word — `echo "a << b"`
    opens no heredoc.

    ⛔ **A `$( … )` INSIDE a double-quoted word is a FRESH quoting context**, and reading
    it as the same quote state blanked everything after it. `_gate_out="$(python - "$@"
    <<'PY' 2>&1` is how THIS REPO'S OWN `entrypoint.sh:1111` opens a heredoc: the `"`
    before `$@` was read as CLOSING the outer quote, the `"` after it OPENED one, and
    `<<'PY'` was masked to spaces — so `_shell_heredoc_bodies` answered **0 bodies over
    1138 lines** and the Python body was scanned as shell commands, where its `if`
    opened a construct nothing closes (`_shell_control_flow_lines` depth stuck at 1, 548
    lines marked "may not have run"). A heredoc operator inside the substitution is a
    live OPERATOR, so the substitution's own characters stay VISIBLE and the outer quote
    resumes at its matching `)`.
    """
    masked: list[str] = []
    quote: str | None = None
    escaped = False
    #: Each `$( … )` opened INSIDE a quoted word, as [the quote to RESUME, paren depth
    #: since]. An empty stack leaves this scanner exactly as it was.
    substitutions: list[list] = []
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if escaped:
            masked.append(" ")
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            masked.append(" ")
            escaped = True
            index += 1
            continue
        if quote is not None:
            #: ⛔ `$((` is ARITHMETIC, not a command substitution — `_shell_mask_arithmetic`
            #: already models it (a `<<` there is a LEFT SHIFT). Reclassifying it made the
            #: mask hide the `$(` from that pass, leave the `<<` standing, and read every
            #: following line as a HEREDOC BODY: `x="$((1<<2))"` between two exports scored
            #: the last one UNCONDITIONAL (`ON` where bash has `0`, and an `if` guard that
            #: follows was skipped as a body line) — a false ARM, measured both directions
            #: (fresh review of `#12902`, P1). `$((` keeps the normal quoted path.
            if (quote == '"' and char == "$" and index + 2 < length
                    and line[index + 1] == "(" and line[index + 2] != "("):
                substitutions.append([quote, 0])
                quote = None
                masked.append("  ")
                index += 2
                continue
            masked.append(" ")
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            masked.append(" ")
            quote = char
            index += 1
            continue
        if substitutions:
            if char == "(":
                substitutions[-1][1] += 1
            elif char == ")":
                if substitutions[-1][1] == 0:
                    #: The substitution CLOSES: the outer quote resumes, and this `)`
                    #: is a quoted character again.
                    quote = substitutions.pop()[0]
                    masked.append(" ")
                    index += 1
                    continue
                substitutions[-1][1] -= 1
        masked.append(char)
        index += 1
    return "".join(masked)


def _shell_mask_arithmetic(line: str) -> str:
    """``line`` with every ARITHMETIC span (`$(( … ))`, `(( … ))`) blanked to spaces.

    ⛔ **A `<<` inside an arithmetic context is a LEFT SHIFT, not a heredoc operator.**
    `x=$((1<<2))` names no delimiter, but the operator scan matched the `<<`, read `2`
    as a delimiter word, queued a body and swallowed every following line as data —
    MEASURED: `x=$((1<<2))` then `export FLAG=1` publishes `OFF` while bash exports `1`
    (the same false-HOLD direction the commented-out opener produced, one construct
    over). `(( x = 1 << 2 ))` is the same shape.

    Depth-counted on parentheses, so a nested `$(( (a+b) << 2 ))` closes at the right
    place, and offsets are preserved so a match on the mask can be read from the
    original. ⚠️ Declared bound: a construct this scanner does not model (a `<<` inside
    a `$( … )` command substitution, or in `$[ … ]`) is left alone — nothing here
    invents a span it is not sure of, so the worst case is the pre-fix reading.
    """
    masked = list(line)
    index = 0
    length = len(line)
    while index < length:
        if line.startswith("$((", index) or line.startswith("((", index):
            start = index
            depth = 0
            while index < length:
                if line[index] == "(":
                    depth += 1
                elif line[index] == ")":
                    depth -= 1
                    if depth == 0:
                        index += 1
                        break
                index += 1
            for blank in range(start, index):
                masked[blank] = " "
            continue
        index += 1
    return "".join(masked)


def _shell_control_flow_lines(text: str) -> set[int]:
    """The 1-BASED lines whose commands may NOT have run, because control flow owns them.

    ⛔ **A BRANCH IS A CONDITIONAL OPERAND one construct over, and the reader scored it
    anyway.** `if true; then export FLAG=0; else export FLAG=1; fi` publishes the LAST
    branch's value (`ON`) while bash runs only the first (`0`) — MEASURED, and the same
    false-ARM direction the `&&` / `||` operands had (fresh review of `#12902`). A `case`
    arm is the mirror: `case x in x) export FLAG=1 ;; esac` published `OFF` for a file
    bash arms. This reader cannot evaluate a test, so a flag-relevant command inside (or
    sharing a line with) such a construct is reported `indeterminate` and the FILE is
    held `UNMEASURED` — the treatment `_shell_commands`' conditional operands get, which
    is the whole point of the three-valued rule.

    Nesting is counted (an `if` inside a `while` is depth 2), and a one-line construct
    (`if …; then …; fi`) is caught by the keyword test rather than by depth, since its
    depth returns to zero before the next line is read.

    ⚠️ Declared bound: a keyword produced by an expansion (`eval`, a word built at run
    time) is not seen here — the same class as the channel's other declared bounds.
    """
    keywords = {"if", "for", "while", "until", "case", "select"}
    #: ⛔ **A CLOSER CLOSES ONLY THE CONSTRUCT THAT OPENED IT.** Counting every `done` as
    #: a decrement let a WORD inside a `case` body — `x) echo done ;;` — drop the depth to
    #: 0, so the construct stopped being held and an arm that may never run was scored
    #: DEFINITE: `export F=0` / `case x in` / `x) echo done ;;` / `a) export F=1 ;;` /
    #: `esac` read `ON` with `indeterminate: []` where bash has `0` (a FALSE ARM, fresh
    #: review of `#12902`), and the mirror shape dropped the arm. A mismatched closer is
    #: therefore INERT — it does not pop, and the construct stays open.
    closers = {"fi": {"if"}, "done": {"for", "while", "until", "select"},
               "esac": {"case"}}
    bodies: set[int] = set()
    #: ⛔ A HEREDOC BODY IS DATA: a body line is not a command, so its words are not
    #: construct keywords. Skipping them is what stops a body's own `if` from opening a
    #: construct nothing closes (see `_shell_mask_quoted`).
    heredoc_bodies = _shell_heredoc_bodies(text)
    stack: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        if number in heredoc_bodies:
            continue
        masked = _shell_mask_arithmetic(_shell_mask_quoted(_shell_strip_comment(raw)))
        tokens = re.findall(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])",
                            masked)
        touched = False
        for token in tokens:
            if token in keywords:
                stack.append(token)
                touched = True
            elif token in closers:
                touched = True
                if stack and stack[-1] in closers[token]:
                    stack.pop()
        if stack or touched:
            bodies.add(number)
    return bodies


def _shell_heredoc_operator_delimiter(rest: str) -> str | None:
    """The heredoc DELIMITER WORD at the start of ``rest``, or None if there is none.

    Every spelling bash accepts is read: ``<<WORD``, ``<<'WORD'``, ``<<"WORD"`` and
    ``<<\\WORD`` — and the quoting only suppresses EXPANSION inside the body, it does not
    change where the body ENDS (bash(1) §"Here Documents").
    """
    rest = rest.lstrip(" \t")
    if not rest:
        return None
    if rest[0] in "'\"":
        close = rest.find(rest[0], 1)
        return rest[1:close] if close > 0 else None
    if rest[0] == "\\":
        rest = rest[1:]
    # ⛔ The DELIMITER is a shell WORD, and it may begin with a NON-WORD character:
    # `cat <<.EOF` / `cat <<-x` / `cat <<=END` are all legal, and a `[A-Za-z0-9_]` start
    # read them as "no delimiter here" — so the heredoc body was scanned as commands and
    # a body `export FLAG=1` published a FALSE ARM (fresh review of `#12902`, P2).
    # Metacharacters cannot appear in it, so they terminate the word.
    match = re.match(r"[^\s;&|<>()]+", rest)
    return match.group(0) if match else None


def _shell_delimiter_is_static(word: str | None) -> bool:
    """Can this heredoc DELIMITER be compared against a line WITHOUT running bash?

    ⛔ `cat <<$D` is EXPANDED by the shell before the body is read (`D=EOF` makes bash look
    for `EOF`), and a backticked or command-substituted word is the same class. A reader
    that takes the literal `$D` as the delimiter searches for a terminator bash never
    looks for, so it finds the wrong body — the fail-OPEN direction (fresh review of
    `#12902`, P2: `D=EOF / export FLAG=0 / cat <<$D / export FLAG=1 / $D` measured
    `reader ON, bash 0`). Everything after such an operator is UNMEASURED instead.
    """
    if not word:
        return False
    return "$" not in word and "`" not in word


def _shell_unresolved_heredoc_lines(text: str) -> set[int]:
    """1-BASED lines carrying a heredoc whose DELIMITER this reader cannot know.

    ⛔ **An expanded or unword delimiter fails OPEN if it is ignored.** `cat <<$D` with
    `D=EOF` OPENS the operator, and `_shell_heredoc_operator_delimiter` returns None for
    `$D` — so no body was queued and every line below was scanned as a COMMAND. Measured
    by the fresh review of `#12902` (P2):

        D=EOF / export FLAG=0 / cat <<$D >/dev/null / export FLAG=1 / $D
          bash: 0        reader: ON       (a FALSE ARM)

    `cat <<~ >/dev/null` is the same shape (`~` is a valid delimiter word bash accepts).
    The body's EXTENT is therefore unknown, not absent, so the caller reports the line
    `indeterminate` and holds the FILE — the fail-closed half. The docstring of
    `_shell_heredoc_bodies` used to claim this class was named in
    `DECLARED_CHANNEL_BOUNDS`; it is handled here instead, which is stronger.
    """
    unresolved: set[int] = set()
    #: ⛔ A LINE THAT IS ALREADY A KNOWN HEREDOC BODY IS DATA, so an operator spelled in
    #: it is not an operator. Scanning it held a file bash arms — a false HOLD produced by
    #: `_shell_heredoc_bodies`' mirror image (measured by the fresh review of `#12902`, P3):
    #:
    #:     cat <<EOF / cat <<$D / EOF / export FLAG=1
    #:       bash: FLAG=1      reader: UNMEASURED, bodies={2}, unresolved={2}
    #:
    #: — the SAME line was both a body and an unresolved delimiter. Skip what is already
    #: known to be a body; an unresolved operator that is genuinely a COMMAND is still
    #: named below.
    bodies = _shell_heredoc_bodies(text)
    for number, raw in enumerate(text.splitlines(), 1):
        if number in bodies:
            continue
        masked = _shell_mask_arithmetic(_shell_mask_quoted(_shell_strip_comment(raw)))
        for match in _SHELL_HEREDOC_OP.finditer(masked):
            rest = raw[match.end():]
            # A `<<-` already consumed the dash; whatever follows must be a WORD bash can
            # compare a line against. A bare word, a quoted one and a backslashed one are
            # all STATIC; an EXPANDED one (`$D`, backticks) is not.
            word = _shell_heredoc_operator_delimiter(rest)
            stripped_rest = rest.strip()
            if not _shell_delimiter_is_static(word):
                if not stripped_rest or stripped_rest[0] in ";&|)":
                    continue        # no operand at all: a SYNTAX ERROR, handled as opaque
                unresolved.add(number)
    return unresolved


def _shell_heredoc_bodies(text: str) -> set[int]:
    """The 1-BASED line numbers that are HEREDOC BODIES — data, never commands.

    ⛔ **A heredoc body is an ARGUMENT, not a script.** bash reads every line between the
    operator and its terminator as text handed to the command, so nothing in it runs.
    The per-line export model scored it anyway, and did so in BOTH directions (measured):

    * body `export FLAG=1` on an otherwise silent script published `ON` — `bash -c
      'cat <<\'EOF\' >/dev/null; export FLAG=1; EOF; env'` has **no** FLAG;
    * body `FLAG=0` after a real `export FLAG=1` published `OFF` — `bash -c 'export
      FLAG=1; cat <<\'EOF\' >/dev/null; FLAG=0; EOF; env'` has `FLAG=1`.

    The second is the direction this PR introduced (the per-line model is what lets a
    plain assignment inside a body reach `_assigned_value` with `exported=True`), so it
    is a regression against `main` as well as a reading the run did not measure.

    ⛔ **Declared bounds**, not left implicit:

    * a heredoc whose OPERATOR is itself produced by an expansion (`eval`, a `$(…)`
      command substitution that emits `<<EOF`) is not seen here — the same class as the
      channel's other declared shell bounds, decided by execution rather than text;
    * a **CRLF-terminated** script. This walk reads the file in TEXT mode, so line endings
      are normalised and `EOF\r` arrives as `EOF`, while bash sees the `\r`, does NOT
      terminate the heredoc, and keeps consuming the rest of the file as its body. The
      reader is therefore OPTIMISTIC on such a file. Declared rather than half-converted
      because the same normalisation applies to every channel's reader, and because a
      CRLF shell script cannot EXECUTE at all (`#!` line ends in `\r`, so the kernel looks
      for an interpreter named `/bin/bash\r`). A file that cannot run is not a deployment.

    ⚠️ The NEARER shape, an EXPANDED DELIMITER (`cat <<$D`), is NOT left to that bound:
    the operator is visible and the delimiter is not, so `_shell_unresolved_heredoc_lines`
    marks the line and the caller HOLDS the file rather than scanning the body as commands
    (fresh review of `#12902`, P2 — measured `reader ON, bash 0` on
    `D=EOF / export FLAG=0 / cat <<$D / export FLAG=1 / $D`).

    A TERMINATOR line is the one that equals the delimiter, after leading tabs when the
    operator was `<<-`; it is NOT a body line, so it is still scanned like any other
    command (it is inert text to bash, but this reader does not need to know that as long
    as it is not scored as part of the body).
    """
    bodies: set[int] = set()
    pending: list[tuple[str, bool]] = []
    #: ⛔ An operator with NO delimiter (`cat << ; …`) is a SYNTAX ERROR: bash parses
    #: nothing after it, so nothing in the rest of the file runs. Reading on published the
    #: arm that follows it — a FALSE ARM on a script that cannot execute at all (fresh
    #: review of `#12902`, P2). Everything from that line on is therefore opaque.
    opaque = False
    for number, raw in enumerate(text.splitlines(), 1):
        if opaque:
            bodies.add(number)
            continue
        if pending:
            delimiter, strip_tabs = pending[0]
            candidate = raw.lstrip("\t") if strip_tabs else raw
            # ⛔ EXACT, not `.rstrip()`: bash does NOT terminate a heredoc on a line
            # carrying anything but the delimiter, and tolerating trailing space here
            # would resume scanning INSIDE a body — the fail-OPEN direction.
            if candidate == delimiter:
                pending.pop(0)
            else:
                bodies.add(number)
            continue
        # ⛔ A `#` COMMENT OPENS NO HEREDOC. The operator is matched on a quote-masked
        # copy — and the COMMENT is stripped first, because `# cat <<EOF` is prose: bash
        # runs the lines below it, while a scan that honoured the commented operator
        # would swallow them as a body (measured: `bash -c '# cat <<EOF\nexport
        # FLAG=1'` exports FLAG, and this scanner read line 2 as a BODY). Offsets still
        # line up in `raw` because stripping only truncates the tail.
        masked = _shell_mask_arithmetic(_shell_mask_quoted(_shell_strip_comment(raw)))
        for match in _SHELL_HEREDOC_OP.finditer(masked):
            rest = raw[match.end():]
            delimiter = _shell_heredoc_operator_delimiter(rest)
            if delimiter is None:
                # ⛔ A trailing `<<` with NO operand (`cat << ; …`) is a SYNTAX ERROR: bash
                # parses nothing after it, so the rest of the file is opaque. Everything
                # else with no parseable word is handled as an EXPANDED delimiter below.
                if rest.strip() and rest.strip()[0] not in ";&|)":
                    break
                opaque = True
                bodies.add(number)
                break
            if not _shell_delimiter_is_static(delimiter):
                # ⛔ `cat <<$D` is EXPANDED by the shell (`D=EOF` → bash looks for `EOF`),
                # so the literal word is NOT the terminator and the body's extent is
                # unknown. Queueing the literal would find the WRONG body — the fail-OPEN
                # direction (measured `reader ON, bash 0`). The caller holds the file.
                break
            pending.append((delimiter, match.group(1) == "-"))
    return bodies


def _shell_command_changes_ATTRIBUTE(command: str, flag: str) -> bool:
    """Does ONE command change WHETHER ``flag`` is exported, rather than only its VALUE?

    ⛔ **The distinction is load-bearing, and it is the difference between a deferred
    decision and a held file.** A conditional VALUE change (`cond && export FLAG=1`) is
    legitimately overridden by a later definite assignment — `cond && export F=1; export
    F=0` runs `F=0` whatever `cond` did — so `LAST-WINS` is correct there. An
    ATTRIBUTE change is not overridden: it decides the MEANING of every assignment after
    it, so scoring a later hit `ON` publishes a verdict the run never measured.

    MEASURED (fresh review of `#12902`, P1) — both read `ON`, bash exports nothing:

        'set -a' / 'true && set +a' / 'FLAG=1'
        'export FLAG=1' / 'true && export -n FLAG' / 'FLAG=1'
    """
    if _shell_set_cluster_allexport(command) is not None:
        return True
    if flag in _shell_unset_values(command):
        return True
    # ⛔ NOT `is not None`: `_shell_unset_target` returns `"other"` for an unset of a
    # DIFFERENT name (and for `-f`/`-n`, which name another namespace), and testing the
    # presence of an answer made EVERY `unset` flag business — so `cond && unset OTHER_VAR`
    # held the file UNMEASURED for ever, a permanent row-1 hold over an entrypoint whose
    # flag nothing was ambiguous about. The docstring above promises the opposite, and the
    # control that was supposed to cover it used `echo`, which never reaches this clause
    # (fresh review of `#12902`, P2).
    if _shell_unset_target(command, flag) in ("value", "unknown"):
        return True
    parsed = _shell_export_args(command)
    if parsed is not None:
        names, _assigned, options, _values = parsed
        if flag in names and ("n" in options or "f" in options):
            return True
    return False


def _shell_command_affects_flag(command: str, flag: str) -> bool:
    """Does ONE simple command change whether ``flag`` reaches the environment?

    Used to decide whether a CONDITIONAL operand (`… && export FLAG=1`) is the flag's
    business at all: a conditional operand that never touches the flag is silence, not an
    unmeasured reading, so the file must not be held for it.

    ⛔ ``set -a`` / ``set +a`` COUNT, even though they never name the flag: allexport is
    what decides whether a bare `FLAG=1` later in the file is exported, so a CONDITIONAL
    allexport change is exactly as unmeasurable as a conditional `export FLAG=1` — and
    leaving it out let that sentence in `DECLARED_CHANNEL_BOUNDS` claim more than the
    reader does.
    """
    if _shell_set_cluster_allexport(command) is not None:
        return True
    parsed = _shell_export_args(command)
    if parsed is not None and flag in parsed[0]:
        return True
    if flag in _shell_unset_values(command):
        return True
    # ⛔ `in ("value", "unknown")`, never `is not None` — see
    # `_shell_command_changes_ATTRIBUTE`. `unset OTHER_VAR` names another variable, so it
    # revokes nothing this reader scores. (Measured by the fresh review of `#12902`, P2:
    # `export FLAG=1` then `true || unset SOME_OTHER` exported `FLAG=1` in bash while the
    # walk published `deployment on=False`.)
    if _shell_unset_target(command, flag) in ("value", "unknown"):
        return True
    return _assigned_value(command, flag) is not None


def _shell_strip_comment(line: str) -> str:
    """``line`` with a trailing shell COMMENT removed, quote- and escape-aware.

    ⛔ **A `#` comment is not shell syntax, and reading it as such destroyed a real
    DISARM** (fresh review of #12902, P1). `_shell_commands` tracked quotes and
    escapes but not comments, so an operator INSIDE a comment was executed as
    grammar: `export FLAG=0   # CPU & memory` returned NO commands at all (the lone
    `&` hit the subshell early-return, dropping the command before it), and
    `export FLAG=0   # off; FLAG=1` split into two commands and scanned the commented
    text as an assignment. Measured at the pre-fix head: `deployment["on"]` read
    `True` for an entrypoint bash runs OFF, and `origin/main` read it `OFF` — so this
    was a REGRESSION, not a carried bound.

    bash's rule is the one implemented: a `#` starts a comment only at the START of a
    word — the beginning of the line, or after blank space or an operator — and never
    inside quotes. `echo a#b` keeps its `#` (bash prints `a#b`), `$#` and `${#name}`
    are parameter syntax (the character before is `$` / `{`), and a backslash-escaped
    `#` keeps its literal.
    """
    index = 0
    length = len(line)
    quote: str | None = None
    escaped = False
    previous = ""
    while index < length:
        char = line[index]
        if escaped:
            previous = char
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            escaped = True
            index += 1
            continue
        if quote is not None:
            if char == quote:
                quote = None
            previous = char
            index += 1
            continue
        if char in "'\"":
            quote = char
            previous = char
            index += 1
            continue
        # ⛔ `<` and `>` are OPERATORS too, so a `#` right after one starts a comment
        # (`bash -c 'echo a >#f'` is a syntax error, not a file named `#f`) — leaving them
        # out contradicted the rule stated above and read an arm for a script bash refuses
        # to run (fresh review of `#12902`, P2).
        if char == "#" and previous in ("", " ", "\t", ";", "&", "|", "(", ")",
                                        "<", ">"):
            return line[:index]
        previous = char
        index += 1
    return line


#: ⛔ A CONTROL-FLOW KEYWORD is not part of the command that follows it. `if …; then
#: export FLAG=1; fi` hands the scanner the command `` then export FLAG=1``, whose leading
#: word made `_shell_export_args` return None — so the assignment landed in NO bucket and
#: the file read `OFF` over a deployment bash arms (a false HOLD, measured). The keywords
#: are stripped from the FRONT of each command, which is the only place they can appear.
_SHELL_LEADING_KEYWORD = re.compile(
    r"(?:if|then|elif|else|fi|do|done|while|until|for|case|esac|select|in|time)[ \t]+")

#: ⛔ A `case` ARM opens with its PATTERN (`x) export FLAG=1 ;;`, `*.json) …`), which is
#: not part of the command — the pattern made `_shell_export_args` return None, so the arm
#: landed in no bucket and a `case`-guarded export read `OFF` (measured). The pattern is one
#: alternative or an ALTERNATION (`_SHELL_CASE_PATTERN_LIST`) with bash's OPTIONAL leading
#: `(`, so a FUNCTION definition (`f() {`) is untouched: the parenthesis that opens the empty
#: parameter list is not preceded by `case … in`, and its `)` is not preceded by a word the
#: sharing grammar accepts (`_SHELL_CASE_ARM_PATTERN.match("f() { …")` is `None`).
#: ⛔ ONE definition of a `case` PATTERN LIST: one alternative, or any number separated
#: by `|` with optional spaces (`x)`, `x|y)`, `prod|staging|dev)`, `prod | staging )`), with
#: bash's optional leading `(` (`case $E in (prod|staging) …`), which may be followed by
#: SPACES before the first alternative (`case $E in ( prod | staging ) …`, measured: bash
#: ARMS that spelling). `\(?` alone dropped it, so the arm landed in NO bucket and the file
#: published a DEFINITE `OFF` over a shape the run never measured (fresh review of
#: `#12902`, P2).
#: A two-element-unspaced-only form dropped the rest — 36 of this repo's tracked arms — and
#: the arm then landed in NO bucket (fresh review of `#12902`, P2).
#: ⛔ An ALTERNATIVE is a PATTERN, and a pattern may be QUOTED — quote removal happens
#: before matching (bash(1) 3.2.5.2), so `case "x y" in "x y") export FLAG=1 ;; esac`
#: MATCHES and arms the file (measured). The single class here excluded a space, so a
#: quoted pattern was not a pattern: the arm never matched, landed in no bucket, and the
#: file published a definite `OFF` with an empty `indeterminate` bucket — the same false
#: PASS as the quoted SUBJECT, on the pattern side (fresh review of `#12902`, P2).
_SHELL_CASE_ALTERNATIVE = (r"(?:[^ \t(){};&|)'\"\\]|\\.|\"[^\"]*\"|'[^']*')+")
_SHELL_CASE_SEPARATOR = r"[ \t]*\|[ \t]*"
_SHELL_CASE_PATTERN_LIST = (r"\(?[ \t]*" + _SHELL_CASE_ALTERNATIVE +
                            r"(?:" + _SHELL_CASE_SEPARATOR + _SHELL_CASE_ALTERNATIVE + r")*"
                            r"[ \t]*\)")

_SHELL_CASE_ARM_PATTERN = re.compile(r"^" + _SHELL_CASE_PATTERN_LIST + r"[ \t]+")

#: ⛔ A `case` arm's SUBJECT and `in` sit between the keyword and the pattern, and the
#: splitter hands the scanner all of it: `case x in x) export FLAG=1 ;; esac` becomes
#: ``x in x) export FLAG=1``, whose leading `x in ` blocked `_SHELL_CASE_ARM_PATTERN` (it
#: anchors at position 0). The arm therefore landed in NO bucket and the file published a
#: DEFINITE `OFF` over a deployment bash arms — exactly the reading `_shell_control_flow_lines`
#: says it refuses, one spelling over (fresh review of `#12902`, P2: the multi-line spelling
#: was pinned and read `UNMEASURED`, the one-line spelling was neither pinned nor fixed). The
#: subject form is stripped ONLY after the `case` keyword itself (see
#: `_shell_strip_leading_keywords`) and only when a PATTERN WORD and its `)` follow it, so
#: `for x in a b` (a loop's word list) and a line bash refuses to parse (`echo in y) …`) are
#: untouched.
#: ⛔ The SUBJECT is a shell WORD, not a run of "simple" characters. Enumerating the
#: excluding set (braces, quotes, `$`) rejected every spelling that QUOTES or
#: PARAMETERISES the subject — `case "${ENV}" in prod) export FLAG=1 ;; esac` and
#: `case ${ENV:-prod} in prod) …` are ordinary bash (the `case` word "undergoes
#: parameter expansion … before the shell attempts to match", bash(1) 3.2.5.2), and
#: both published a DEFINITE `OFF` with an empty `indeterminate` bucket — a false PASS
#: in the direction this PR exists to close, and a regression the safer spelling
#: CAUSED: the unquoted `case $ENV in prod)` control read `UNMEASURED`. The SUBJECT is any
#: shell WORD that ends at the ` in ` before the pattern list — quotes, `${…}`, `$( … )` and
#: backticks included, spaces and all — so it is matched as a non-greedy span gated by the
#: ` in ` + pattern list that must follow, not as a character class: `case $(uname -s) in
#: Linux) export FLAG=1 ;; esac` is ordinary bash and ARMS (measured), and a class that
#: excludes SPACES scored it a definite `OFF` (fresh review of `#12902`, P1/P2).
_SHELL_CASE_SUBJECT = r".+?"
_SHELL_CASE_SUBJECT_PATTERN = re.compile(
    r"^" + _SHELL_CASE_SUBJECT + r"[ \t]+in[ \t]+" + _SHELL_CASE_PATTERN_LIST + r"[ \t]*")

#: ⛔ A PATTERN POSITION is where a `case` arm's pattern list begins: the first alternative,
#: bare or after `case <subject> in` — OR after a bare `in`, because bash lets the head be
#: SPLIT (`case $E` / `in prod|staging|dev) …`, measured). It is what tells the splitter that
#: a `|` is an ALTERNATION inside the pattern (`prod|staging)`) rather than the pipe
#: operator. ⛔ Without the bare-`in` arm a split head published a DEFINITE verdict over a
#: shape `DECLARED_CHANNEL_BOUNDS` promises is held — measured both ways (`export FLAG=1`
#: then `case $E` / `in prod|staging|dev) export FLAG=0 ;;` read `ON` where bash is `0`; the
#: armed variant read `OFF` where bash is `1`), and the same line without a `|` read
#: `UNMEASURED` — so the bar was what made a held shape definite (fresh review of `#12902`,
#: P2).
_SHELL_CASE_PATTERN_POSITION = re.compile(
    r"^(?:case[ \t]+" + _SHELL_CASE_SUBJECT + r"[ \t]+in[ \t]+|in[ \t]+)?" +
    r"\(?[ \t]*" +
    _SHELL_CASE_ALTERNATIVE +
    r"(?:" + _SHELL_CASE_SEPARATOR + _SHELL_CASE_ALTERNATIVE + r")*$")

#: ⛔ The rest of a pattern ALTERNATION — `|word)`, `|word|word)`, `| word | word )` — with
#: the `)` that closes the arm, ANY number of alternatives. It matched a TWO-element,
#: unspaced alternation only, so `prod|staging|dev)` (36 occurrences in this repo's tracked
#: shell) and `prod | staging)` fell through to the lone-`|` subshell return and were
#: DROPPED — a definite verdict over a held shape, and MEASURED as a false `ON` where bash
#: disarms (`E=prod / export FLAG=1 / case $E in prod|staging|dev) export FLAG=0 ;; esac`
#: → reader `ON`, bash `0`; fresh review of `#12902`, P2). Matched against the line from the
#: `|`, which is why it anchors at position 0.
_SHELL_CASE_PATTERN_REST = re.compile(
    _SHELL_CASE_SEPARATOR + _SHELL_CASE_ALTERNATIVE +
    r"(?:" + _SHELL_CASE_SEPARATOR + _SHELL_CASE_ALTERNATIVE + r")*" + r"[ \t]*\)")


def _shell_case_open_lines(text: str) -> set[int]:
    """The 1-BASED lines an open `case` construct covers, including the line that opens it.

    ⛔ **A `case` ARM's pattern is strippable ONLY inside a `case`.** Stripped from an
    ARBITRARY command, `foo|bar) export FLAG=1` read `ON` while bash refuses the line
    (`syntax error near unexpected token ')'`, exit 2, nothing exported) — a FALSE ARM in
    the certification direction (fresh review of `#12902`, P3). The same rule is what lets
    a PATTERN ALTERNATION's `|` be kept without keeping an `a|b` pipeline, so the answer
    has to be a property of the CONSTRUCT, not of the line's shape.

    A one-line construct (`case x in x|y) export FLAG=1 ;; esac`) counts, because the
    line carries its own `case`. Nesting is counted, and `esac` closes one level. Quoted
    text and comments are masked first, so a `case` inside a string or a comment opens
    nothing.
    """
    covered: set[int] = set()
    depth = 0
    for number, raw in enumerate(text.splitlines(), 1):
        masked = _shell_mask_arithmetic(_shell_mask_quoted(_shell_strip_comment(raw)))
        words = set(re.findall(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])",
                               masked))
        opens = "case" in words
        closes = "esac" in words
        if depth > 0 or opens:
            covered.add(number)
        depth = max(depth + (1 if opens else 0) - (1 if closes else 0), 0)
    return covered


def _shell_strip_leading_keywords(text: str, in_case: bool = False) -> str:
    """``text`` with any leading shell KEYWORDS (`then`, `do`, `!`, …) removed.

    ``in_case`` says the line is covered by an open `case` (``_shell_case_open_lines``);
    the bare ARM strip below is gated on it, because a pattern outside a `case` is not a
    pattern.
    """
    while True:
        stripped = text.strip()
        if stripped.startswith("!") and (len(stripped) == 1
                                         or stripped[1] in " \t("
                                         or stripped.startswith("!=")):
            if stripped.startswith("!="):
                return stripped
            text = stripped[1:]
            continue
        # A `{ … }` GROUP is unconditional in bash, and its brace is not part of the
        # command: `{ export FLAG=1; }` splits into ``{ export FLAG=1`` and `` }``, and the
        # leading brace made the export unparseable — a false HOLD on a spelling this
        # repo's own entrypoint uses for its grouped cleanups.
        if stripped.startswith("{") and (len(stripped) == 1 or stripped[1] in " \t"):
            text = stripped[1:]
            continue
        match = _SHELL_LEADING_KEYWORD.match(stripped)
        if match:
            text = stripped[match.end():]
            # ⛔ ONLY A `case` HAS A SUBJECT. Applied as a generic fallback, the form
            # ``<word> in <word>)`` stripped an ARM out of a line bash refuses to parse:
            # `echo in y) export FLAG=1` read `ON` while bash exits with
            # `syntax error near unexpected token ')'` and exports nothing — a FALSE ARM in
            # the certification direction, introduced by the one-line-`case` fix (fresh
            # review of `#12902`, P3). Reaching it through the `case` keyword is the only
            # way the subject exists.
            if match.group(0).strip() == "case":
                subject = _SHELL_CASE_SUBJECT_PATTERN.match(text)
                if subject:
                    text = text[subject.end():]
            continue
        # ⛔ A PATTERN OUTSIDE A `case` IS NOT A PATTERN: `foo|bar) export FLAG=1` is a
        # line bash refuses (syntax error, nothing exported), and stripping its
        # pseudo-arm published `ON` — a FALSE ARM (fresh review of `#12902`, P3). The
        # strip is reachable again only when a `case` construct covers the line.
        if not in_case:
            return stripped
        arm = _SHELL_CASE_ARM_PATTERN.match(stripped)
        if not arm:
            return stripped
        text = stripped[arm.end():]


def _shell_commands(line: str, in_case: bool = False) -> list[tuple[str, bool]]:
    """Split ONE shell line into the parent-shell commands, and say which are CONDITIONAL.

    Returns ``(command, conditional)`` pairs in execution order. ``conditional`` is True
    for the operand of a ``&&`` / ``||`` list — a command that runs ONLY IF its test
    passes. The first command of the line is unconditional; every command after the
    first ``&&`` / ``||`` is conditional, because a conditional list is right-associative
    and each later operand depends on the ones before it.

    ⛔ **A line is not one command.** `set -a; set +a;` runs BOTH, and reading only the
    first left the allexport state ARMED where bash has already ended it — a FALSE ARM
    (measured: `bash -c 'set -a; set +a; FLAG=1; env'` has no FLAG). `set -a; FLAG=1` is
    the same root in the guarded direction: the assignment was skipped entirely, so a
    genuinely exported value read as a plain shell variable.

    ⛔ **A SUBSHELL operator ENDS the parent's view.** `set -a &` backgrounds the `set`
    and `export FLAG=1 |cat` pipes it, so NEITHER reaches the parent environment — but
    treating `&` / `|` as ordinary separators published the arm (`bash` has no FLAG).
    The command BEFORE the operator is therefore DROPPED and the rest of the line is not
    claimed: a real job/pipeline evaluation is the half a text reader cannot do, and
    dropping is the conservative half it can honestly take.

    ⛔ **A COMMENT IS STRIPPED FIRST** (`_shell_strip_comment`): an operator in a
    comment is prose, and treating it as grammar dropped a real disarm — see that
    function. The comment is stripped BEFORE splitting, so no returned command carries
    one and the callers' `_assigned_value` never reads commented-out text as a value.
    """
    line = _shell_strip_comment(line)
    commands: list[tuple[str, bool]] = []
    current: list[str] = []
    #: True once a `&&` / `||` has been crossed: everything after it is CONDITIONAL.
    after_conditional = False
    quote: str | None = None
    escaped = False
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if escaped:
            current.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            current.append(char)
            escaped = True
            index += 1
            continue
        if quote is not None:
            current.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            current.append(char)
            index += 1
            continue
        if char == ";":
            # ⛔ `;` ENDS the and-or list, so what follows is UNCONDITIONAL again:
            # `a && b; export FLAG=1` runs the export whatever `a`/`b` did. Carrying the
            # flag across the `;` read a real arm as unmeasured — a false HOLD, the
            # mirror of the false ARM this whole branch is about (measured by this
            # lane's own adversarial pass before review).
            commands.append((_shell_strip_leading_keywords("".join(current), in_case),
                              after_conditional))
            current = []
            after_conditional = False
            index += 1
            continue
        if char in "&|":
            # ⛔ A REDIRECTION IS NOT A SUBSHELL (`>&`, `<&`, `&>`, `&>>`, `>|`): the
            # early return below DROPS the command and everything after it, so
            # `export FLAG=0 >/dev/null 2>&1` lost a real DISARM (reader `ON`, bash `0`)
            # and `exec 3>&1; export FLAG=1` lost the arm — both measured by the fresh
            # review of `#12902` (P2). The operator character is part of the redirect and
            # changes nothing about the parent shell, so it is appended like ordinary
            # text.
            opens_redirect = False
            if char == "&":
                # `>&` / `<&` (previous char) and `&>` / `&>>` (next chars)
                opens_redirect = (bool(current) and current[-1] in "<>") or \
                    line[index:index + 2] == "&>" or line[index:index + 3] == "&>>"
            elif char == "|":
                opens_redirect = bool(current) and current[-1] == ">"   # `>|` clobber
            if opens_redirect:
                current.append(char)
                index += 1
                continue
            if line[index:index + 2] in ("&&", "||"):
                # ⛔ The LEFT operand is unconditional; the RIGHT one runs only if the
                # test passes (`&&`) or fails (`||`), and this reader cannot evaluate
                # it. Both are emitted, but the flag is sticky from here on: `a && b &&
                # c` makes c depend on b, which already depends on a.
                commands.append((_shell_strip_leading_keywords("".join(current), in_case),
                              after_conditional))
                current = []
                after_conditional = True
                index += 2
                continue
            # ⛔ A `|` INSIDE A `case` PATTERN IS NOT A PIPE (`prod|staging)`, `x|y)`).
            # The subshell return below DROPPED the whole line — every command on it — so a
            # `case`-guarded export landed in NO bucket and the file published a DEFINITE
            # `OFF` over a deployment bash arms: the same P2 class as the one-line `case`
            # spelling, one mechanism over, because the split runs BEFORE any stripping can
            # see the arm (fresh review of `#12902`, P2). A pattern position is a SINGLE word
            # (bare, or after `case <subject> in`) followed by `|word…)`, which no pipe
            # between two real commands looks like — `export FLAG=1 |cat` starts its
            # operand with a SPACE-bearing command, and `|cat)` is not followed by a `)`
            # closing a pattern.
            if (char == "|"
                    and _SHELL_CASE_PATTERN_POSITION.match("".join(current).strip())
                    and _SHELL_CASE_PATTERN_REST.match(line, index)):
                current.append(char)
                index += 1
                continue
            # A SINGLE `&` / `|`: the command so far runs in a SUBSHELL, so neither it
            # nor anything after it is the parent's environment.
            return commands
        current.append(char)
        index += 1
    commands.append((_shell_strip_leading_keywords("".join(current), in_case),
                              after_conditional))
    return commands


def _shell_export_states(text: str, flag: str) -> list[dict]:
    """The export state IN EFFECT at each line for ``flag``, one entry per line.

    The export attribute is a property of a MOMENT, not of the file, so a single
    whole-file set is not the right model. Each entry is:

    * ``exported`` — is ``flag`` in the environment while this line runs?
    * ``publish`` — for a BARE `export flag`, the value that line publishes: whatever
      the shell VARIABLE currently holds. That is this repo's own entrypoint idiom
      (`FLAG=...` then `export FLAG`), and it is how bash behaves — `export NAME`
      exports an existing variable **without changing its value**.
    * ``exported`` / ``publish`` / ``unexport`` / ``values`` — each is a LIST with one
      entry per ``_shell_commands`` element on the line, read by the caller at the
      COMMAND index. ⛔ They were one scalar per LINE, and the caller applied that
      single line-final dict to every command on it: `unset FLAG; export FLAG=1`
      published `OFF` (bash has `1`) because the LAST command's state decided the
      first, and the disarming declaration was counted once per command — two
      identical entries for one source line (fresh review of #12902, P2). A line that
      is not ONE command cannot carry ONE state.

    ⛔ **What a whole-file set got wrong, each measured as a false ARM or a false HOLD:**

    1. **`export FLAG=1` exports `FLAG` exactly as `export FLAG` does** — the matcher
       that accepted only the BARE form ignored it, so a later plain `FLAG=0` was not a
       decision and the file published `ON` while bash runs `0` (`#12549` defect 4).
    2. **`unset FLAG` REVOKES it** — the variable *and* its export attribute are gone, so
       a later plain `FLAG=1` is a shell variable the process never sees. A whole-file set
       kept the name and read that assignment as a decision: `main` `OFF` → `ON` on
       `export FLAG=0; unset FLAG; FLAG=1` (fresh review, P1). `unset -f`/`-n` name a
       FUNCTION / a NAMEREF and must NOT revoke the variable; the QUOTED target
       (`unset "FLAG"`) does revoke it.
    3. **`export -n FLAG` revokes it** (`help export`: *"-n remove the export property
       from each NAME"*) **while RETAINING the value** — so a later bare `export FLAG`
       re-publishes it, and clearing the value here published a false OFF (fresh review,
       P2-3).
    4. **`set -a` (allexport) is not a file-level shortcut** — it means every variable
       ASSIGNED while it is in force gets the export attribute. `set -a` followed by
       `export FLAG=1; export -n FLAG` leaves the flag OUT of the environment, which a
       file-wide `None` ("everything exported") published as `ON` (fresh review, P2-2).
       Allexport is therefore the machine's INITIAL state, and each assignment re-confers
       the attribute exactly as bash does.
    """
    lines = text.splitlines()
    allexport = False
    exported = False
    current: str | None = None
    states: list[dict] = []
    #: ⛔ A HEREDOC BODY IS DATA, NOT COMMANDS. `cat <<'EOF' … EOF` makes every line
    #: between the operator and its terminator an argument to `cat`, so nothing in it
    #: runs — but the per-line model scored it, in BOTH directions (fresh review of
    #: `#12902`): a body `export FLAG=1` published an ARM for a flag bash never sets, and
    #: a body `FLAG=0` after a real `export FLAG=1` published a DISARM for a deployment
    #: bash runs armed (measured: `bash -c 'export FLAG=1; cat <<\'EOF\' >/dev/null;
    #: FLAG=0; EOF; env'` has `FLAG=1`). Precedent in this module: `_yaml_block_scalar_bodies`
    #: exists for the identical rule one grammar over.
    heredoc_bodies = _shell_heredoc_bodies(text)
    control_lines = _shell_control_flow_lines(text)
    case_open_lines = _shell_case_open_lines(text)
    for number, line in enumerate(lines, 1):
        #: ⛔ ONE ENTRY PER COMMAND, as LISTS read at the COMMAND index by the caller.
        #: They were one scalar per LINE, and the caller applied that single line-final
        #: dict to every command on it: `unset FLAG; export FLAG=1` published `OFF`
        #: (bash has `1`) because the LAST command's state decided the first, and one
        #: source line was counted as two identical disarming declarations (fresh review
        #: of `#12902`, P2). A line that is not ONE command cannot carry ONE state.
        #: ``values`` is the value the variable holds BEFORE each parent-shell command on
        #: the line runs — bash evaluates a `${FLAG:-…}` default against THAT value, so
        #: `_resolved_assignment` needs it (on `F=0; export F=${F:-1}` the second command
        #: must see `0`, not the line-start state).
        #: ⛔ No inert marker field: an earlier revision carried `heredoc_body` here and
        #: wrote it in both arms while NOTHING read it (the caller recomputes
        #: `_shell_heredoc_bodies` itself), so it documented an intent no code acted on
        #: (fresh review of `#12902`, P2). The body line is still emitted, with one neutral
        #: entry, so `len(states) == len(lines)` and `shell_exports[number - 1]` stays
        #: aligned for the lines that follow it.
        states.append({"exported": [], "publish": [], "unexport": [], "values": []})
        if number in heredoc_bodies:
            states[-1]["values"].append(current)
            continue
        # ⛔ ONE LINE IS NOT ONE COMMAND: `set -a; set +a;` runs BOTH, and reading only
        # the FIRST left the allexport state ARMED where bash has already ended it — a
        # FALSE ARM (measured: `bash -c 'set -a; set +a; FLAG=1; env'` has no FLAG).
        # Each PARENT-shell command on the line is applied in ORDER; a `&` / lone `|`
        # subshell boundary ends the parent's view (`_shell_commands`). `set -a`/`set
        # +a` are ORDERED, not a file-wide flag: allexport marks the variables *created
        # or modified AFTERWARDS* (bash(1)), so an assignment BEFORE `set -a` is a plain
        # shell variable and `set +a` ends the mode.
        for command, conditional in _shell_commands(
                line, number in case_open_lines and number in control_lines):
            # ⛔ A BRANCH is a conditional operand one construct over: a command inside an
            # `if`/`case`/loop may not have run, and this reader cannot evaluate the test.
            # The caller holds the file for it; here it changes no state (fresh review of
            # `#12902` — `if true; then export FLAG=0; else export FLAG=1; fi` published
            # the LAST branch while bash runs the first).
            conditional = conditional or number in control_lines
            states[-1]["values"].append(current)
            states[-1]["exported"].append(exported)
            states[-1]["unexport"].append(False)
            states[-1]["publish"].append(None)
            text = command.strip()
            if not text:
                continue
            # ⛔ A CONDITIONAL operand runs only if its test passes, and this reader
            # cannot evaluate the test. Applying it either way would state a reading the
            # run did not measure, so it changes NO state here — the caller reports the
            # line as UNMEASURED (fresh review of `#12902`, P1).
            if conditional:
                continue
            allexport_change = _shell_set_allexport(text)
            if allexport_change is not None:
                allexport = allexport_change
                continue
            parsed = _shell_export_args(text)
            if parsed is not None:
                names, assigned, options, values = parsed
                if flag not in names:
                    continue
                if "f" in options:
                    # ⛔ `-f` selects FUNCTIONS and OUTRANKS `-n`: `export -nf F` asks bash to
                    # remove the export attribute from a FUNCTION, so the VARIABLE stays
                    # exported. Testing `n` first published a DISARM (and a
                    # `unset_declarations` entry) for a line that changed nothing (fresh
                    # review, P2-5) — a cause the run did not measure.
                    continue
                if "n" in options:
                    exported = False
                    states[-1]["unexport"][-1] = True   # the value is RETAINED
                    # ⛔ RETAINED does not mean UNCHANGED: the option removes the
                    # export attribute and does NOT discard an assignment it is given —
                    # `bash -c 'export FLAG=1; export -n FLAG=0; export FLAG; env'`
                    # prints `FLAG=0` (MEASURED). Ignoring the argument kept `current`
                    # on the value the revocation line had just replaced, so a later
                    # bare `export FLAG` republished it and a deployment whose last
                    # word is `0` read `ON` — a FALSE ARM, the direction this
                    # instrument exists to close (fresh review cycle 3, P1).
                    if flag in assigned:
                        value = values.get(flag)
                        if value is not None:
                            current = value
                else:
                    if flag in assigned:
                        # `export FLAG=v` also SETS the variable: the value a later bare
                        # `export FLAG` publishes is this one. ⛔ Read from the ARGUMENT
                        # LIST, not from the line's leading token — `export OTHER=1 FLAG=0`
                        # assigns FLAG on the same line, and a line-start-scoped value
                        # dropped it, so no decision was appended and the earlier truthy
                        # line published a FALSE ARM (fresh review, P1). `publish` carries
                        # it because the caller prefers `_assigned_value`, which is
                        # line-start-scoped and returns None for this spelling.
                        value = values.get(flag)
                        if value is not None:
                            current = value
                            states[-1]["publish"][-1] = value
                    else:
                        states[-1]["publish"][-1] = current
                    exported = True
                continue
            if flag in _shell_unset_values(text):
                exported, current = False, None
                states[-1]["unexport"][-1] = True
                continue
            value = _assigned_value(text, flag)
            if value is not None:
                current = value
                # `set -a`: an assignment RE-CONFERS the attribute, so THIS line is already
                # exported — and the state recorded above (taken before the line ran) must
                # say so, or the assignment reads as a plain shell variable.
                if exported or allexport:
                    exported = True
                    states[-1]["exported"][-1] = True
    return states


def _shell_line_is_exported(line: str, flag: str,
                            exported: bool | None) -> bool:
    """Does ``line`` put ``flag`` into the environment of what this script runs?"""
    if exported is None:
        return True
    stripped = line.strip()
    # ⛔ SPACE OR TAB: `export\tFLAG=1` is legal shell and exports, and the space-only
    # test dropped it while the bare-export matcher above already accepted `\s+`.
    if re.match(r"^export[ \t]", stripped):
        return True
    match = _SHELL_ASSIGN.match(line)
    if not match or match.group("name") != flag:
        return False
    return exported


#: ⛔ **The compose line-scope readers are GONE (`#12549`).** `_compose_contexts`,
#: `_is_unset_declaration` and their key regexes answered "which scope is this LINE
#: in" from indentation — a grammar question (`anchors`, `merge keys`, `flow style`,
#: `env_file:`, `extends:`) that only compose's own resolver answers, and the shapes
#: it got wrong were the defect list this lane closes. `_compose_channel` reads the
#: resolved model instead, including `build.args`/`labels` scoping, so there is no
#: second opinion left to disagree with it.
#:
#: The SHELL channel keeps its line reader below — see `DECLARED_CHANNEL_BOUNDS` for
#: why (a shell's value is decided by execution, not by text).


def _resolved_assignment(value: str, flag: str,
                         prior: str | None = None) -> tuple[bool, str]:
    """``(resolved, literal)`` for an assigned value that may be a shell default.

    `entrypoint.sh`'s own form is `export VAR="${VAR:-default}"` — a DEFAULT, which
    arms the process when nothing overrides it, so reading the raw token as a value
    made every such line read OFF. Two shapes are resolved here:

    * `${FLAG:-1}` / `${FLAG-1}` / `$FLAG` with a literal default → the default;
    * anything else that references another variable (`${OTHER}`, `${FLAG:+x}`) is
      INDETERMINATE, and the caller must not read it as silence — the same
      doctrine as an unreadable file, one line down.

    ⛔ **A DEFAULT ONLY APPLIES WHEN THE VARIABLE IS NOT ALREADY SET** — reading the
    default unconditionally published an ARM for a gate bash keeps OFF (fresh review
    of #12902, P1). Measured: `bash -c 'export F=0; export F=${F:-1}; echo $F'`
    prints `0`, while the walker read the `:-1` and published `entrypoint.sh=ON`.
    ``prior`` is the value the SHELL STATE MACHINE has already tracked for this
    variable at this command (`_shell_export_states` → ``values``) — the model
    knows it and the resolver was never told. The shell channel therefore passes
    it; compose/YAML callers pass nothing and keep the literal reading.

    The three operator spellings differ and this follows bash, not a simplification:

    * `:-` / `:=` substitute when the name is UNSET **or NULL (empty)**;
    * `-` / `=` substitute only when the name is UNSET, so an empty-but-set value
      survives (`bash -c 'F=; echo "${F-1}"'` prints nothing).

    ``prior is None`` means the file never assigned it — an INHERITED value this
    file-reader cannot see — so the default stands, which is the pre-existing and
    documented reading for a runtime default.
    """
    if not value.startswith("$"):
        return True, value
    match = re.fullmatch(
        r"\$\{?(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
        r"(?:(?P<op>:?[-=])(?P<default>[^}]*))?\}?", value)
    if not match:
        return False, ""
    if match.group("name") != flag or match.group("default") is None:
        return False, ""
    if prior is not None:
        # ⛔ A PRIOR VALUE THAT IS ITSELF AN EXPANSION IS NOT A VALUE. `export FLAG=${
        # OTHER}` then `export FLAG=${FLAG:-1}` leaves `current` as the raw text
        # `${OTHER}`, and `is_truthy` would read that string as a literal OFF — a
        # measured answer to a question the run never measured. UNMEASURED instead.
        if prior.startswith("$"):
            return False, ""
        # `:-`/`:=` treat an EMPTY value as unset; `-`/`=` do not.
        if prior != "" or not match.group("op").startswith(":"):
            return True, prior
    return True, match.group("default").strip().strip("'\"")


#: ⛔ There is deliberately NO truthy vocabulary in this module. The values a
#: shipped config can use to switch a flag ON are `tortoise/env_truthy.py`'s
#: `TRUTHY` — *"The single declared env-truthiness contract (#4097)"*, whose own
#: docstring enumerates the five divergent conventions it replaced. A local
#: tuple would be a sixth mirror and nothing would pin it to the contract, while
#: `embed_gate.embed_gate_enabled()` reads the contract: if the contract narrowed
#: (e.g. dropped `on`, V3 in that docstring), `FLAG=on` would read ON to this
#: instrument and OFF to the gate — the one input that moves bullet 1, failing
#: OPEN (review round 10, P3). `flag_in_shipped_configs` imports it per call.


#: A YAML block-scalar HEADER: `|` or `>` plus the optional chomping/indent
#: indicators, introduced as a mapping value (`note: >-`) or a sequence entry
#: (`- |`) — YAML 1.2.2 §8.1, <https://yaml.org/spec/1.2.2/#81-block-scalar-styles>.
#: The indicator must introduce the node, so `run: echo hi |` does not match. The
#: mapping KEY is captured because the KEY decides what the body IS (below).
_BLOCK_SCALAR_HEADER = re.compile(
    r"^\s*(?:-\s*)?(?:(?P<key>[A-Za-z_][\w.\-]*)\s*:\s*)?"
    r"[|>](?:[+-]?[1-9]?|[1-9][+-]?)?\s*(?:#.*)?$")

#: The block-scalar KEYS the CI EXECUTES, on the workflow surface only.
#: GitHub runs the body of `jobs.<job_id>.steps[*].run` (and `defaults.run`) as
#: shell commands — *"each line runs in the same shell"* — so an `export
#: FLAG=1` inside one IS a shipped setting, in shell syntax. Every other key a
#: block scalar can hang off (`note:`, `description:`, `if:`, …) is text.
#: Scoped to `.github/workflows` on purpose: a `run:` key in `config/*.yml` is
#: that tool's own field, not something this CI executes.
EXECUTED_BLOCK_KEYS = frozenset({"run"})

#: The config surfaces whose block-scalar bodies can be EXECUTED (see above).
WORKFLOW_SURFACE = ".github/workflows"


def _yaml_block_scalar_bodies(text: str) -> dict[int, str]:
    """The 1-based line numbers that are the BODY of a YAML block scalar.

    Mapped to the KEY that introduced the scalar (lowercased; `""` when the
    header is a bare sequence entry, `- |`), because the key decides whether the
    body is documentation or a command — see `EXECUTED_BLOCK_KEYS`.

    ⛔ **A block scalar is a SCALAR NODE, never a YAML mapping**: YAML 1.2.2
    models block scalars as a scalar node style (§8.1) structurally separate
    from block mappings (§8.2.2), *"Block scalar formats … all express
    strings"* — so no line inside a body can be a mapping ENTRY, and
    `_assigned_value` (which scans per LINE, with no notion of YAML structure)
    read a body line shaped like `TORTOISE_EMBED_GATE: 1` as a shipped ON.

    ⛔ **But "not a mapping entry" is not "documentation"** (review round 17,
    P3). On `.github/workflows` a `run: |` body is a SHELL SCRIPT the CI runs
    (<https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepsrun>:
    *"each line runs in the same shell"*), so `export TORTOISE_EMBED_GATE=1`
    there is an executed setting that this walk used to count as PROSE — it
    reported `documented_only: 1` and `set ON in: none` over a workflow that
    sets it, the measured-looking-nowhere shape this instrument refuses
    elsewhere. The caller therefore scans a body introduced by an executed key
    and skips (and REPORTS) the rest.

    **Wrong outcome named:** `score_rule_bullet` reads
    `shipped["deployment"]["on"]` as `on_by_default` (since `#11455`; the
    per-surface reading, never `shipped["on"]` alone and never the ambient env),
    which is the clause separating bullet 1's `PARTIAL` from `MET` once `#5090`'s
    remaining writers are resolved. This
    repo's documentation of THIS flag already lives in a `>-` block
    (`config/v4-mechanisms.yml:426-433`), so the natural edit (a usage line
    added inside that block) was the one shape that tripped it; and CI is where
    a flag would actually be TURNED ON, which is the opposite error.

    Only called for `.yml`/`.yaml` surfaces: `.env`, Dockerfile and shell files
    have no block scalars, and applying it there could only drop real
    assignments.
    """
    body: dict[int, str] = {}
    in_block = False
    header_indent = 0
    body_indent: int | None = None
    key = ""
    for number, line in enumerate(text.splitlines(), 1):
        indent = len(line) - len(line.lstrip())
        if in_block:
            if not line.strip():
                # A blank line inside the block is still scalar content.
                body[number] = key
                continue
            if body_indent is None:
                body_indent = indent
            if indent > header_indent and indent >= body_indent:
                body[number] = key
                continue
            # Dedented: the scalar ends, and THIS line may be a new header.
            in_block = False
        header = _BLOCK_SCALAR_HEADER.match(line)
        if header:
            in_block, header_indent, body_indent = True, indent, None
            key = (header.group("key") or "").lower()
    return body


def _strip_inline_comment(text: str) -> str:
    """Drop a `#` comment introduced by a SPACE **or a TAB**.

    ⛔ One helper, because the two hand-rolled strips disagreed: `" #"` missed a
    TAB-preceded comment, so `- FLAG\t# disable` and `FLAG=\t# empty` vanished from
    every bucket (fresh review of PR #12474, P3). The white-space axis is the same one
    `ENV`/`export` are read on, so it is fixed in one place.
    """
    return re.split(r"[ \t]#", text, maxsplit=1)[0].rstrip()


def _assigned_value(line: str, flag: str) -> str | None:
    """The value ``line`` ASSIGNS to ``flag``, or `None` when it is a mention.

    ⛔ **An assignment, not a substring.** The previous shape asked "does this
    line contain the flag, and is the next token truthy?", which reads a line
    that *documents* the flag as a shipped ON — measured on three shapes this
    repo's own surfaces contain: plain prose (`Set FLAG=1 to enable`), a
    workflow step NAME (`- name: verify FLAG=1 takes effect`), and a commented
    list item (`- # FLAG=1`, where the `#` check ran before the dash strip).
    That is the one input that can flip bullet 1 to `MET` without measuring
    (`score_rule_bullet`), so a prose edit must not be able to move it.

    The assignment shapes are the ones a shipped config actually uses —
    compose map `KEY: value`, compose array `- KEY=value`
    (<https://github.com/compose-spec/compose-spec> `container_spec.md`
    §environment), and the shell/Dockerfile `export`/`ENV`/`ARG` prefixes. A
    bare `KEY` with no separator is a **declaration with no value** (compose
    spec: "the variable is unset"), so it is not ON.

    Returns the raw value token (quotes stripped, trailing `#` comment
    dropped), or `None` if the flag is not the KEY of an assignment.
    """
    stripped = line.strip()
    # A whole-line comment, a YAML document marker, or an INI/TOML comment.
    if not stripped or stripped[0] in "#;" or stripped.startswith("---"):
        return None
    # ⛔ `-` starts a YAML LIST ITEM (`- KEY=1`, the compose `environment:`
    # array form), so it is stripped BEFORE the comment test — otherwise
    # `- # FLAG=1` passes the comment check and reads ON.
    stripped = stripped.lstrip("-").lstrip()
    if not stripped or stripped[0] in "#;":
        return None
    # ⛔ Dockerfile instruction NAMES are case-insensitive, so `env FLAG=1` arms the
    # container exactly like `ENV FLAG=1` — and reading only the uppercase spelling
    # published "silent" over an image whose container really has the flag (fresh
    # review of PR #12474, P3; measured, and pre-existing). `export` stays
    # case-SENSITIVE because that is shell, not Dockerfile.
    # ⛔ A SPACE **or a TAB** separates the keyword from its arguments — for a
    # Dockerfile instruction (`ENV\tFLAG=1`) AND for the shell's `export` — and
    # accepting only the space read both OFF, which is the same false HOLD the
    # lowercase fix closed, on the white-space axis (fresh review of PR #12474, P3).
    # ⛔ `export` stays case-SENSITIVE (shell is), unlike `ENV`/`ARG`; the two axes are
    # separate and each was measured. A tab-separated `export` used to be dropped in
    # silence — no hit, no `outside_runtime`, no `indeterminate` — while this module's
    # own `_SHELL_BARE_EXPORT` already accepted `\s+` for the same keyword (review of PR
    # #12474, round 4).
    # ⛔ Matched on the ORIGINAL line: `ENV`/`ARG` case-insensitively (Dockerfile),
    # `export` case-SENSITIVELY (shell) — matching the uppercased line would have made
    # the lowercase literal `export` unmatchable, which is the same reading-in-the-wrong-
    # case defect the Dockerfile arm was fixed for.
    dockerfile_instruction = re.match(r"^(?P<kw>ENV|ARG)[ \t]+", stripped, re.IGNORECASE)
    legacy_value_form = False
    if dockerfile_instruction:
        legacy_value_form = dockerfile_instruction.group("kw").upper() == "ENV"
        stripped = stripped[dockerfile_instruction.end():].lstrip()
    else:
        shell_export = re.match(r"^export[ \t]+", stripped)
        if shell_export:
            stripped = stripped[shell_export.end():].lstrip()
    # ⛔ A Multi-KEY `ENV` LINE ASSIGNS EVERY PAIR ON IT, and only the LEADING key was
    # ever a decision: `ENV FLAG=1` then `ENV LANG=C.UTF-8 FLAG=0` read `ON` over an
    # image whose environment really holds `0` (measured with `docker build` +
    # `docker run` while this walk published `{'Dockerfile': 'ON'}`, `on: True`, and
    # `indeterminate: []`/`outside_runtime: []` — nothing in ANY bucket). The
    # `ENV key=value key2=value2` form is the Dockerfile's own multi-assignment
    # spelling, so every pair is read rather than only the first (fresh review, P1).
    # ⛔ Docker decides the FORM from the FIRST word after `ENV`; the walker decided from
    # "does the line contain `=`". `ENV OTHER FLAG=1` is the LEGACY form — it sets OTHER to
    # the whole rest of the line — so harvesting `FLAG=1` out of it published an arm the
    # image does not have (measured: `docker run … env` shows `OTHER=TORTOISE_EMBED_GATE=1`
    # and no FLAG; the same one-line-discriminator class as the legacy `#` fix).
    if (legacy_value_form and "=" in stripped
            and "=" in stripped.split()[0]):
        pairs = {m.group("name"): m.group("value").strip("'\"")
                 for m in _DOCKERFILE_ENV_PAIR.finditer(stripped)}
        if flag in pairs:
            # ⛔ The DICT takes the LAST pair, which is what Docker and bash both do for
            # a name assigned twice on one line: `ENV FLAG=1 FLAG=0` builds an image with
            # `0` (measured with `docker build` + `docker run`), so returning the FIRST
            # was a false ARM (fresh review, P2). This branch is reached whenever the
            # line carries `=`, so the single-pair spelling is unchanged.
            # ⛔ NOT `or None`: an EMPTY value is an ASSIGNMENT. `ENV FLAG=` builds an image
            # with `FLAG=` — falsy — so folding it into None made the line produce NO
            # decision, an EARLIER `ENV FLAG=1` stood, and the row published `gate enabled
            # by default: True` over a disarmed image (measured with `docker build` +
            # `docker run`; a false PASS).
            return pairs[flag]
    # The flag must be the KEY: at the start of the line, followed by `=` or
    # `:` and nothing but the value. `Set FLAG=1 to enable` and
    # `name: verify FLAG=1 takes effect` fail here, which is the point.
    if not stripped.startswith(flag):
        return None
    # `KEY : value` is valid YAML (the space before the indicator is not part
    # of the key), so the separator is looked for after an `lstrip`.
    rest_raw = stripped[len(flag):]
    rest = rest_raw.lstrip()
    if rest[:1] not in ("=", ":"):
        # ⛔ The LEGACY Dockerfile form, `ENV KEY value`, sets KEY to the REST OF THE
        # LINE — it is the same instruction/spacing axis as the case and tab fixes, and
        # reading it as a mention published "silent" over an image that has the flag
        # (fresh review of PR #12474, P3; measured `ENV FLAG 1` → OFF). The separator is
        # tested on the RAW remainder, because `lstrip` is what erased it. Scoped to
        # ENV: no other surface has this form, and `ARG` never reaches the process.
        if not (legacy_value_form and rest_raw[:1] in (" ", "\t")):
            return None
        # ⛔ A trailing `#` IS PART OF THE VALUE in this form. Docker's legacy
        # `ENV KEY value` sets KEY to the REST OF THE LINE — a `#` starts a comment only
        # at the START of a line — so `ENV FLAG 1 # enable the gate` builds an image whose
        # value is the whole string `1 # enable the gate`, which this module's own
        # truthiness contract scores FALSE. Stripping it published `ON` over that image
        # (measured with `docker build` + `docker run`; fresh review, P1).
        legacy = rest.strip().strip("'\"")
        return legacy or None
    value = _strip_inline_comment(rest[1:]).strip()
    # A genuine assignment's value is ONE token, optionally followed by a
    # comment (`FLAG=1  # enable`). Words after it mean the line is prose
    # about the flag, not a setting of it — ⛔ EXCEPT the Dockerfile
    # MULTI-ASSIGNMENT form `ENV FLAG="1" PYTHONUNBUFFERED=1`, where every later
    # token carries its own `=`: prose tokens do not, so that test separates the two
    # (fresh review of PR #12474, P3; measured `ENV FLAG="1" OTHER=1` → OFF, a false
    # HOLD on a form Docker's own grammar defines).
    value = _strip_inline_comment(value).strip()
    tokens = value.split()
    if len(tokens) > 1 and not all("=" in token for token in tokens[1:]):
        return None
    value = tokens[0] if tokens else ""
    # ⛔ A TRAILING SHELL OPERATOR is not part of the value: `export FLAG=1;` runs
    # `FLAG=1` and the `;` ends the command. Reading the token whole gave `1;`, which is
    # not truthy, so an ARMED entrypoint read `OFF`. The operator-gluing class was already
    # fixed for `unset` (see `_shell_unset_values`) and not for assignments (fresh review,
    # P2).
    value = _SHELL_OPERATOR_TAIL.sub("", value)
    value = value.strip("'\"")
    if len(value.split()) > 1:
        return None
    return value


def _channel_for(posix: str) -> str | None:
    """Which channel, if any, a resolved READER answers for this path.

    ⛔ Only the two channels phase 1 converts (`#12549`). `dockerfile` and
    `entrypoint` intentionally return `None`: they keep the line reader and their
    declared bounds (`DECLARED_CHANNEL_BOUNDS`), and routing them here would make this
    function's "resolved" promise false for them.
    """
    if posix in COMPOSE_BASE_NAMES or (
            posix.startswith("docker-compose") and posix.endswith((".yml", ".yaml"))):
        return "compose"
    # Every `.toml` in the walk is a Fly manifest: the only TOML surface is
    # `fly.toml`, whose candidates come from `_fly_manifests()` (`fly*.toml`).
    if posix.endswith(".toml"):
        return "fly"
    return None


def _resolve_channel_file(path: Path, posix: str, flag: str,
                          is_truthy) -> dict | None:
    """The RESOLVED reading for a channel that has a resolver, else `None`.

    `None` means "this file's channel is a line reader" — the caller then runs the
    line scan it always did. There is no third case: a file is either resolved by its
    grammar's owner or walked line by line, and which one is published in
    `deployment["channels"]`.
    """
    channel = _channel_for(posix)
    if channel == "compose":
        return _compose_channel(path, flag, is_truthy)
    if channel == "fly":
        return _fly_channel(path, flag, is_truthy)
    return None


def _apply_channel_reading(reading: dict, posix: str, flag: str,
                           buckets: dict) -> str:
    """Fold ONE resolved channel reading into the walk's buckets; return its state.

    The returned state is the FILE's verdict — `ON` (every scope arms it), `OFF` (none
    does), `DISAGREE` (they differ, stated per service) or `UNMEASURED` (the resolver
    refused, or a scope's value could not be resolved).

    ⛔ The unreadable / unresolvable split is the `#12549` defect-1 fix at its source:
    a file the walk READ but whose value the resolver refused lands in ``indeterminate``
    (and so in ``unmeasured``), NEVER in ``unreadable``.
    """
    if not reading.get("ok"):
        reason = reading.get("reason") or "the resolver returned no value"
        buckets["indeterminate"].append(f"{posix}: CHANNEL UNRESOLVED — {reason}")
        buckets["surface_indeterminate"].append(posix)
        return "UNMEASURED"
    resolver = reading.get("resolver") or ""
    scopes = reading.get("scopes") or {}
    if reading.get("mentioned") and posix not in buckets["mentions"]:
        buckets["mentions"].append(posix)
    for hit in reading.get("outside_runtime") or ():
        buckets["outside_runtime"].append(hit)
    for scope, detail in sorted(scopes.items()):
        verdict = detail.get("verdict")
        value = detail.get("value")
        reason = detail.get("reason") or ""
        where = f"{posix}: {(detail.get('path') or scope)}.{flag}"
        if verdict == "ARMED":
            hit = f"{where} = {value!r} [{resolver}]"
            buckets["hits"].append(hit)
            buckets["surface_hits"].append(hit)
            buckets["surface_file_hits"].setdefault(posix, []).append(hit)
        elif verdict == "UNRESOLVED":
            buckets["indeterminate"].append(
                f"{where}: CHANNEL UNRESOLVED — {reason}")
            buckets["surface_indeterminate"].append(posix)
        elif reason.startswith("no value"):
            # ⛔ A value-less declaration is REPORTED in its own bucket, exactly as the
            # line reader reported the compose `- FLAG` spelling (`#12474`): it is the
            # one shape that can take an INHERITED arm away. Two measurements, and the
            # bucket text carries both (fresh review of PR #12902, cycle 5, P2): the
            # resolver returns `null` for it, so compose substitutes the ambient value
            # when the deploying host exports one, and REMOVES the image's `ENV` when it
            # does not (measured with `docker build`/`docker run`). "Takes it from the
            # environment" alone understated the removal half.
            buckets["unset_declarations"].append(
                f"{where} (no value — compose passes the ambient value through, "
                "and CLEARS an inherited one when the host supplies none)")
        elif reason.startswith("set to a non-truthy"):
            # ⛔ A profile-gated value is NOT an override: nothing is inherited in the
            # deployment a default `up` describes, because that deployment never
            # starts the service. Rendering it as "OVERRIDES an inherited value" is a
            # cause the resolver did not measure (it reports `profiles:` on the scope),
            # so the two directions get two sentences.
            if "profile-gated service" in reason:
                buckets["disarming_assignments"].append(
                    f"{where} = {value!r} (DISARMS only when its `profiles:` entry is "
                    "enabled — a default `docker compose up` does not start it)")
            else:
                buckets["disarming_assignments"].append(
                    f"{where} = {value!r} (OVERRIDES an inherited value)")
    verdict = reading.get("verdict")
    if verdict == "UNRESOLVED":
        buckets["surface_indeterminate"].append(posix)
        return "UNMEASURED"
    if verdict == "DISAGREE":
        buckets["surface_disagree"].append(posix)
        return "DISAGREE"
    if verdict == "ARMED":
        return "ON"
    return "OFF"


def flag_in_shipped_configs(flag: str) -> dict:
    """Is ``flag`` switched ON by any shipped configuration, and by WHICH surfaces?

    Returns ``{"on": bool, "files": [...], "searched": [paths],
    "mentions": [paths], "unreadable": [paths], "per_surface": {rel: {...}},
    "armed": [rels], "silent": [rels], "absent": [rels], "unmeasured": [rels],
    "indeterminate": [paths], "outside_runtime": [paths],
    "deployment": {...}}`` — where ``deployment`` carries ``files`` (per-FILE
    state), ``channels`` (the READER applied to each file: `toml:[env]`,
    `shell:export`, `compose`, `dockerfile`), ``builds_from`` (each compose file's
    MEASURED image build reference) and the ``present``/``armed``/``silent``/
    ``absent``/``unmeasured``/``measured``/``on`` reading row 1 uses.

    ⛔ **``on`` answers *any surface arms it* — it is NOT the question DoD row 1
    asks, and reading it as one was the `#11455` defect.** Row 1 published
    ``gate enabled by default: True`` from one bool over six surfaces while the
    surface `docker compose up` actually uses sets nothing: `.env.example` is a
    TEMPLATE that reaches a container only when the deployment declares
    `env_file:`, and this repo's `docker-compose.yml` declares none. A reader could
    then tick `#11086` item 4 (*"row 1's condition reads True"*) and infer item 1
    (*"a deployment built from the shipped config rejects an identifier-only row
    with no operator action"*), which is false for the compose path.

    So the walk reports EVERY surface: `ON` (a read file assigns the flag a truthy
    value), `OFF` (present and read, nothing arms it), `ABSENT` (the path does not
    exist), or `UNMEASURED` (a file in it could not be read, so "silent" would be a
    claim about a surface half of which was never seen). ``deployment`` carries the
    reading row 1 USES: over `DEPLOYMENT_SURFACES` only, its ``on`` is `True`
    **only when every existing deployment surface is armed** — never off one armed
    template.

    ``on`` is kept because dropping `.env.example` from the walk would re-open the
    finding this walk was built for (`set ON in: none` over a tree that arms it):
    the template is REPORTED and excluded from the DEPLOYMENT reading, not removed.

    ⛔ **`searched` is every path the walk READ; `mentions` is the subset whose
    text contains the flag.** They are different questions and the pre-fix code
    answered only the second while documenting it as the first — so for the
    ordinary case this function exists for (a flag set nowhere *and* mentioned
    nowhere) the promised "what 'nowhere' covered" was `[]`, and a documentation
    edit that moved the flag's one prose mention red a falsifier claiming the
    walk had missed a path.

    A flag set nowhere is a measured `False` **only** over the paths actually
    read; `unreadable` names any path the walk could not read (oversize, I/O
    error) so "nowhere" cannot silently exclude a file that does set it — and a
    deployment surface holding an unreadable file is `UNMEASURED`, never silent.

    ⛔ **The same doctrine, one shape over (#12022): an assignment the walk cannot
    RESOLVE holds the file `UNMEASURED`, with ONE exception measured below.**
    `export FLAG="${OTHER}"` may arm the flag, so reading it as silence would be a
    claim about half an assignment; it lands in ``indeterminate`` and the file holds
    as `UNMEASURED`. ⚠️ The exception is the ARM direction only, and it is NARROWER
    than "the last assignment wins": the file is `ON` when a LATER resolvable
    **truthy** assignment arms it (`ENV FLAG="${OTHER}"` then `ENV FLAG=1` → `ON`),
    while a later resolvable **falsy** one does NOT clear the `UNMEASURED`
    (`ENV FLAG="${OTHER}"` then `ENV FLAG=0` still holds `UNMEASURED`, not `OFF`) —
    a known over-reading in the CONSERVATIVE direction, declared here and pinned as
    such rather than described as a rule the walk implements. The unresolvable line
    is REPORTED in ``indeterminate`` in EVERY order, so the exception cannot turn a
    half-read assignment back into silence. (Fresh review of PR #12474, twice: the
    first version of this sentence was unconditional, and the second said
    "resolvable" where the walk honours only truthy.) And an assignment in a
    place a deployed process never reads — a TOML key outside `[env]`, a shell
    variable the entrypoint never `export`s — lands in ``outside_runtime`` and is
    REPORTED rather than silently discounted, because a reader has to be able to
    see that the walk found the line and why it is not a shipped default.
    """
    from tortoise.env_truthy import is_truthy

    def _candidates(rel: str) -> list[Path]:
        """The files one `CONFIG_SURFACES` root stands for.

        ⛔ Every DEPLOYMENT root is DISCOVERED from the manifests (#12022), never
        named by a fixed path — a path list is how `fly.toml`'s `[env]` and the
        container entrypoint were missed:

        * `Dockerfile` is a CLASS of file, not one filename (see
          `DEPLOYMENT_SURFACES`): this repo ships `Dockerfile.hosted` and
          `Dockerfile.selfhost` and no plain `Dockerfile`, so an exact match walked
          none of the image build files while reporting the surface `ABSENT`.
        * `fly.toml` is the platform's own manifest name (`fly*.toml`).
        * `entrypoint` is the script the IMAGE RUNS, read out of the
          `ENTRYPOINT`/`CMD` of the build files above (`_entrypoint_scripts`), so
          the surface is `ABSENT` when nothing names a script — never a guess at
          `entrypoint.sh`.
        """
        if rel == "Dockerfile":
            return _image_build_files()
        if rel == "fly.toml":
            return _fly_manifests()
        if rel == "entrypoint":
            return _entrypoint_scripts()
        if rel in COMPOSE_BASE_NAMES:
            # ⛔ Only the name compose SELECTS is a deployment file; a superseded name
            # is reported through `_compose_superseded_files`, not measured here —
            # measuring it would attribute an arm/disarm to a file nothing reads.
            return [p for p in _compose_files() if p.name == rel]
        target = REPO_ROOT / rel
        return ([target] if target.is_file()
                else sorted(target.rglob("*")) if target.is_dir() else [])

    hits: list[str] = []
    searched: list[str] = []
    mentions: list[str] = []
    unreadable: list[str] = []
    documented_only = 0
    # ⛔ Reported, never dropped: a line this walk cannot resolve — an assignment of the
    # flag to a value it cannot read (`export FLAG="${OTHER}"`, `${FLAG:+x}`), or a
    # COMPUTED NAME in an `unset` (`unset "$FLAG"`), which may or may not remove the
    # variable — and an assignment in a place a deployed process never reads (`fly.toml`'s
    # `[build.args]`, or a shell variable the entrypoint never `export`s). Both are the
    # shapes where reading "silent" would be a claim about a line the walk did not
    # understand.
    indeterminate: list[str] = []
    outside_runtime: list[str] = []
    # ⛔ The TWO directions that can take an arm AWAY, reported separately: an entry
    # that fixes NO VALUE for the variable (a shell `unset`, or a compose entry with no
    # value — which compose hands to the ambient environment), and one that assigns it a
    # NON-truthy value, which OVERRIDES the image's `ENV` with that value.
    unset_declarations: list[str] = []
    disarming_assignments: list[str] = []
    per_surface: dict[str, dict] = {}
    #: Every RESOLVED channel file's reading, keyed by path — the structured form of
    #: what the row prints (`#12549`): per-service verdicts, the resolver that answered,
    #: and the reason a scope could not be resolved.
    resolved_channels: dict[str, dict] = {}
    for rel in CONFIG_SURFACES:
        target = REPO_ROOT / rel
        candidates = _candidates(rel)
        present = bool(candidates) or target.exists()
        surface_hits: list[str] = []
        surface_searched: list[str] = []
        surface_unreadable: list[str] = []
        surface_indeterminate: list[str] = []
        #: ⛔ Files an ATTRIBUTE-level conditional left unknowable. Kept apart from
        #: `surface_indeterminate` because the two are downgraded differently: a
        #: deferred VALUE decision is overridden by a later definite assignment
        #: (LAST-WINS), while an attribute change decides the MEANING of every
        #: assignment after it and may not be overridden by anything.
        surface_attribute_indeterminate: set[str] = set()
        #: The HIT strings the attribute override retracts — they are removed from the
        #: surface and global hit lists, not merely from `file_states`.
        retracted_hits: list[str] = []
        surface_file_hits: dict[str, list[str]] = {}
        # ⛔ A resolved channel's per-FILE verdict (ON/OFF/DISAGREE/UNMEASURED) and the
        # files whose services DISAGREE. Both are kept beside the line-derived
        # `surface_file_hits` because a resolver channel never appends a decision to
        # the line machinery — it has no lines (`#12549`).
        channel_states: dict[str, str] = {}
        channel_readings: dict[str, dict] = {}
        surface_disagree: list[str] = []
        surface_buckets = {
            "hits": hits, "mentions": mentions, "searched": searched,
            "unreadable": unreadable, "surface_unreadable": surface_unreadable,
            "indeterminate": indeterminate,
            "surface_indeterminate": surface_indeterminate,
            "unset_declarations": unset_declarations,
            "disarming_assignments": disarming_assignments,
            "outside_runtime": outside_runtime,
            "surface_hits": surface_hits,
            "surface_disagree": surface_disagree,
            "surface_file_hits": surface_file_hits,
        }
        # ⛔ LAST WINS, per file: `ENV FLAG=1` then `ENV FLAG=0` (or two `export`s) leaves
        # the container with 0, and counting ANY truthy line read the file ARMED —
        # a false PASS on the deployment population this lane widened, and the one concept
        # on which the compose reader (which reported the override) disagreed with the
        # Dockerfile and shell readers (fresh review of PR #12474, P2). The decisions are
        # DEFERRED so the file's state is the LAST one, and a shadowing assignment is
        # reported instead of vanishing.
        # ⛔ AND THE STATE IS PER FILE, so the decision list is REBUILT for each one: it
        # used to be initialised outside this loop and flushed per file, so a file that
        # appended NO decision inherited the PREVIOUS file's — reported `ON` with that
        # file's hit text, dropped from `silent`, and flipping `deployment["on"]` on the
        # ORDER the filenames sort in. Both orderings were reachable with this repo's own
        # `Dockerfile.hosted` / `Dockerfile.selfhost` names (fresh review of PR #12474, P1).
        for path in candidates:
            if not path.is_file():
                continue
            posix = path.relative_to(REPO_ROOT).as_posix()
            decisions: list[tuple[bool | None, str, str]] = []
            try:
                if path.stat().st_size > 2_000_000:
                    unreadable.append(posix)
                    surface_unreadable.append(posix)
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                unreadable.append(posix)
                surface_unreadable.append(posix)
                continue
            searched.append(posix)
            surface_searched.append(posix)
            # ⛔ ── A channel WITH a resolver is read by its resolver, NOT by the line
            # loop below (`#12549`), and it is read BEFORE the `flag not in text`
            # shortcut: a compose file can arm the flag through a shape whose text does
            # not contain the flag at all — an `env_file:` entry, or an anchor/merge key
            # resolved from a shared block. Reading the text first made that arm
            # invisible, which is the same class as defect 3.
            channel_reading = _resolve_channel_file(path, posix, flag, is_truthy)
            if channel_reading is not None:
                channel_readings[posix] = channel_reading
                channel_states[posix] = _apply_channel_reading(
                    channel_reading, posix, flag, surface_buckets)
                continue
            if flag not in text:
                continue
            mentions.append(posix)
            # ⛔ A block scalar's body is SCALAR CONTENT, so it is never a YAML
            # mapping entry — but on the workflow surface a body the CI
            # EXECUTES (`run: |`) is a shell setting, not prose. Documentation
            # bodies are skipped and COUNTED; executed ones are scanned like any
            # other line (review round 17, P3).
            bodies = (_yaml_block_scalar_bodies(text)
                      if posix.endswith((".yml", ".yaml")) else {})
            workflow = posix.startswith(WORKFLOW_SURFACE + "/")
            # `fly.toml` is read by its resolver (`_fly_channel`), so the TOML
            # TABLE-SCOPED line reader that used to stand here is gone: a line walk
            # cannot see a quoted key, a dotted key, an inline table or a `[env]`
            # written after `[[services]]`.
            # A shell script's environment is what it EXPORTS, not every variable
            # it assigns — `entrypoint.sh` is discovered from the image's
            # `ENTRYPOINT`, and its `export VAR="${VAR:-default}"` form is how a
            # deployment really gets a runtime default.
            shell_exports = (_shell_export_states(text, flag)
                             if posix.endswith(".sh") else None)
            # ⛔ ONE LINE IS NOT ONE COMMAND (see `_shell_commands`): a shell line carrying
            # `set -a; FLAG=1` exports FLAG, while `set -a; set +a;` ENDS the mode — read as
            # a single command, the first spelling lost a REAL arm and the second published
            # an arm bash had already ended (`bash -c 'set -a; set +a; FLAG=1; env'` has no
            # FLAG). Each PARENT-shell command is scanned as its own line under the SAME
            # source line number, so the per-line state (`shell_exports[number - 1]`) and
            # the reported `file:line` remain the original ones.
            # ⛔ A BRANCH IS A CONDITIONAL OPERAND (see `_shell_control_flow_lines`): a
            # flag-relevant command inside an `if`/`case`/loop may not have run, so it is
            # reported `indeterminate` and the FILE held UNMEASURED, exactly as an
            # `a && b` operand is. Measured before this: `if true; then export FLAG=0;
            # else export FLAG=1; fi` published `ON` (bash runs the `if` branch: `0`) and
            # `case x in x) export FLAG=1 ;; esac` published `OFF` (bash arms it).
            # ⛔ THE SAME RULES APPLY TO A WORKFLOW'S `run:` BODY, which this module
            # deliberately scans as executed shell (`EXECUTED_BLOCK_KEYS`): gating the
            # heredoc/branch analysis on `.sh` alone left a body inside
            # `run: | \n cat <<'EOF' \n export FLAG=1 \n EOF` scored as a COMMAND, so the
            # workflow surface published `ON` for a step that exports nothing (fresh
            # review of `#12902`, P2 — measured). `workflow` is the same predicate the
            # executed-body arm uses.
            reads_shell = posix.endswith(".sh") or workflow
            control_lines = (_shell_control_flow_lines(text)
                             if reads_shell else set())
            case_open_lines = (_shell_case_open_lines(text)
                               if reads_shell else set())
            scan_lines = (
                [(number, index, command, raw,
                  conditional or number in control_lines)
                 for number, raw in enumerate(text.splitlines(), 1)
                 for index, (command, conditional)
                 in enumerate(_shell_commands(
                     raw, number in case_open_lines and number in control_lines))]
                if posix.endswith(".sh")
                else [(number, 0, raw, raw, False)
                      for number, raw in enumerate(text.splitlines(), 1)])
            # ⛔ A HEREDOC BODY IS DATA, NOT COMMANDS (`_shell_heredoc_bodies`). Its lines
            # are counted like a YAML documentation body and never scored, in EITHER
            # direction — a body `export FLAG=1` published a false ARM and a body
            # `FLAG=0` published a false DISARM over a deployment bash runs armed.
            heredoc_bodies = (_shell_heredoc_bodies(text)
                              if reads_shell else set())
            # ⛔ …and a heredoc whose DELIMITER is not knowable (`cat <<$D`, `cat <<~`) is
            # UNMEASURED, not "no body": ignoring it scanned the body as commands and
            # published a FALSE ARM (fresh review of `#12902`, P2).
            unresolved_heredocs = (_shell_unresolved_heredoc_lines(text)
                                   if reads_shell else set())
            if unresolved_heredocs:
                # ⛔ THE EXTENT OF THAT BODY IS UNKNOWN, not absent, so EVERY line from the
                # opener down is a reading the run did not necessarily make: they are
                # marked conditional, which (for a flag-relevant command) reports them
                # `indeterminate` and leaves the file's LAST decision UNKNOWN — i.e. the
                # file is HELD. Marking only the opener left the body scanned as commands
                # (measured: `reader ON, bash 0` on the review's `D=EOF` fixture).
                control_lines = set(control_lines) | set(
                    range(min(unresolved_heredocs), len(text.splitlines()) + 1))
            for number, index, line, shown, conditional in scan_lines:
                # ⛔ Re-applied HERE, not only when `scan_lines` was built: the unknown-
                # extent hold below EXTENDS `control_lines` after that comprehension runs,
                # so a value captured there would miss every line it added.
                conditional = conditional or number in control_lines
                if number in heredoc_bodies:
                    if _assigned_value(line, flag) is not None:
                        documented_only += 1
                    continue
                # ⛔ A heredoc whose terminator this reader cannot know (`cat <<$D`) makes
                # the EXTENT of its body unknown, so every following line is a reading the
                # run did not make: hold the FILE rather than score them (fresh review of
                # `#12902`, P2 — measured `reader ON, bash 0`).
                if number in unresolved_heredocs:
                    indeterminate.append(f"{posix}:{number}: {shown.strip()[:90]}")
                    surface_indeterminate.append(posix)
                    decisions.append((None,
                                      f"{posix}: {shown.strip()[:90]}",
                                      f"{posix}:{number}: {shown.strip()[:90]}"))
                    continue
                # ⛔ A CONDITIONAL operand (`cond && export FLAG=1`) runs only if a test
                # this reader CANNOT evaluate passes, so publishing either answer would
                # state a reading the run did not measure. Both directions were wrong
                # before this (fresh review of `#12902`, P1):
                #   `[ -n "" ] && export TO…GATE=1`  -> read ARM, bash NOT armed
                #   `export …=0` then `cond || export …=1` -> read ARM, bash `0`
                # A `&` / lone `|` is already handled the other way (the operand is
                # DROPPED, since it runs in a subshell); here the command may well have
                # run, so UNKNOWN is the honest answer and holds the file UNMEASURED,
                # exactly as the `unset "$FLAG"` arm below does.
                if conditional and _shell_command_affects_flag(line, flag):
                    indeterminate.append(f"{posix}:{number}: {shown.strip()[:90]}")
                    surface_indeterminate.append(posix)
                    if _shell_command_changes_ATTRIBUTE(line, flag):
                        surface_attribute_indeterminate.add(posix)
                    decisions.append((None,
                                      f"{posix}: {shown.strip()[:90]}",
                                      f"{posix}:{number}: {shown.strip()[:90]}"))
                    continue
                if number in bodies:
                    executed = (workflow
                                and bodies[number] in EXECUTED_BLOCK_KEYS)
                    if not executed:
                        if _assigned_value(line, flag) is not None:
                            documented_only += 1
                        continue
                    # An executed `run:` body: fall through to the real scan,
                    # so a shipped `export FLAG=1` is a HIT, not a note.
                # ⛔ The shell channel's DISARMING direction, and a LAST-WINS decision:
                # `unset FLAG` removes the variable, so it cannot leave an earlier
                # `export FLAG=1` standing. It landed in NO bucket at all before this —
                # not an assignment, not the compose unset spelling — so the file read
                # `ON` with `measured: True` and nothing reported it (fresh review of PR
                # #12474, P2, measured). Reported in `unset_declarations` exactly as the
                # compose value-less spelling is, so the direction is visible, not just
                # scored.
                # ⛔ The channel test is the FILE, not `shell_exports`: keying the arm
                # on it made every allexport entrypoint skip the arm and keep the earlier
                # `export` standing — the same fail-open, still open, on the shape the
                # reader explicitly models (fresh review of PR #12474, P2).
                # ⛔ And BEFORE the exported-assignment gate, which `continue`s on any
                # line that is not an export and would swallow this.
                if posix.endswith(".sh"):
                    target = _shell_unset_target(line, flag)
                    if target == "value":
                        unset_declarations.append(
                            f"{posix}:{number}: {shown.strip()[:90]}")
                        decisions.append((False,
                                          f"{posix}: {shown.strip()[:90]}",
                                          f"{posix}:{number}: {shown.strip()[:90]}"))
                        continue
                    if target == "unknown":
                        # A computed name (`unset "$FLAG"`) may or may not be this flag:
                        # UNKNOWN holds the file UNMEASURED rather than leaving an arm.
                        indeterminate.append(
                            f"{posix}:{number}: {shown.strip()[:90]}")
                        surface_indeterminate.append(posix)
                        decisions.append((None,
                                          f"{posix}: {shown.strip()[:90]}",
                                          f"{posix}:{number}: {shown.strip()[:90]}"))
                        continue
                # ⛔ `export -n FLAG` REMOVES the export attribute (`help export`),
                # so the environment loses the flag here exactly as it does at an
                # `unset` — a DISARMING declaration, reported in the same bucket. It
                # landed in NO bucket before this, which left an earlier
                # `export FLAG=1` standing: a false ARM (fresh review, P1).
                if (posix.endswith(".sh") and shell_exports is not None
                        and shell_exports[number - 1]["unexport"][index]):
                    unset_declarations.append(
                        f"{posix}:{number}: {shown.strip()[:90]}")
                    decisions.append((False,
                                      f"{posix}: {shown.strip()[:90]}",
                                      f"{posix}:{number}: {shown.strip()[:90]}"))
                    continue
                if (shell_exports is not None
                        and not _shell_line_is_exported(
                            line, flag, shell_exports[number - 1]["exported"][index])):
                    if _assigned_value(line, flag) is not None:
                        outside_runtime.append(f"{posix}:{number}: {shown.strip()[:90]}")
                    continue
                # ⛔ A Dockerfile `ARG` is BUILD-TIME: it can feed a later `ENV`, but it
                # never reaches the running container's environment on its own, so
                # `ARG FLAG=1` is not a deployment that carries the flag. Counting it as
                # a hit was a false PASS in the other direction from the ones `#12022`
                # closes — the reader answered "a deployed process never reads this"
                # for `[build.args]` and for unexported shell variables, and answered
                # nothing for the one Dockerfile instruction that has the same property
                # (fresh review of PR #12474, P2, measured: `ARG FLAG=1` read `ON`).
                if (posix.startswith(IMAGE_BUILD_GLOB.rstrip("*"))
                        and re.match(r"^ARG[ \t]+" + re.escape(flag) + r"(?:[ \t=]|$)",
                                     line.strip(), re.IGNORECASE)):
                    outside_runtime.append(
                        f"{posix}:{number}: {shown.strip()[:90]} (build-time ARG)")
                    continue
                value = _assigned_value(line, flag)
                if value is None:
                    # ⛔ A BARE `export FLAG` is a shipped decision: it publishes the
                    # value the shell variable already holds, which is this repo's own
                    # entrypoint idiom (`FLAG=...` then `export FLAG`). Skipping it read a
                    # real arm as silence once the export state became per-line.
                    value = (shell_exports[number - 1]["publish"][index]
                             if shell_exports is not None else None)
                    if value is None:
                        continue
                # ⛔ The value the SHELL MACHINE already holds for this variable at this
                # command (`_shell_export_states` → ``values``), so a self-referencing
                # default (`export F=${F:-1}`) is judged against what bash will really
                # substitute rather than against the default alone (fresh review of
                # #12902, P1). NON-shell channels pass nothing and are untouched.
                resolved, literal = _resolved_assignment(
                    value, flag,
                    prior=(shell_exports[number - 1]["values"][index]
                           if shell_exports is not None else None))
                if not resolved:
                    indeterminate.append(f"{posix}:{number}: {shown.strip()[:90]}")
                    surface_indeterminate.append(posix)
                    # ⛔ A DEFERRED DECISION, not a `continue`: the value this line gives
                    # the flag is UNKNOWN, and it is the LAST assignment, so the file's
                    # effective value is unknown — the earlier truthy line does not
                    # survive it. Skipping the append left `decisions[-1]` on the earlier
                    # truthy value, so `ENV FLAG=1` then `ENV FLAG="${OTHER}"` published
                    # `ON` with `measured: True` while the walk's own docstring promises
                    # an unresolvable assignment holds the file UNMEASURED (fresh review
                    # of PR #12474, P2).
                    decisions.append((None,
                                      f"{posix}: {shown.strip()[:90]}",
                                      f"{posix}:{number}: {shown.strip()[:90]}"))
                    continue
                # ⛔ Deferred, never applied here: the FILE's state is its LAST
                # runtime-relevant assignment (`is_truthy` is decided per line).
                decisions.append((is_truthy(literal),
                                  f"{posix}: {shown.strip()[:90]}",
                                  f"{posix}:{number}: {shown.strip()[:90]}"))
            # ── the file's effective value, once its lines are read (LAST WINS) ──
            if decisions:
                effective_truthy, hit_text, plain_text = decisions[-1]
                if effective_truthy is None:
                    # The LAST assignment is unreadable, so the file's effective value is
                    # UNKNOWN — it cannot be reported arming the flag. `surface_indeterminate`
                    # already holds this file, so the UNMEASURED downgrade below applies.
                    pass
                elif effective_truthy:
                    hits.append(hit_text)
                    surface_hits.append(hit_text)
                    surface_file_hits.setdefault(posix, []).append(hit_text)
                    for truthy, _hit, earlier in decisions[:-1]:
                        # ⛔ DEDUPED HERE TOO, not only in the `else` branch below: since a
                        # value-less compose entry and a shell `unset` are `False`
                        # DECISIONS now, an already-reported `unset` line reached this loop
                        # and was published a SECOND time — under a heading that is false
                        # about it, since an `unset` is not "a value that OVERRIDES it OFF"
                        # (fresh review of PR #12474, P2, measured).
                        if truthy is False and earlier not in unset_declarations:
                            disarming_assignments.append(
                                earlier + " (shadowed by a later truthy value)")
                else:
                    # ⛔ A value-less entry / `unset` is ALREADY named by
                    # `unset_declarations` (same `path:line: text` shape). Appending it here
                    # too published ONE line as two different claims — "1 declaration(s) with
                    # no value UNSET it AND 1 value(s) leave it OFF" — a heading-count
                    # defect in the note a reader trusts (fresh review of PR #12474, P2).
                    if plain_text not in unset_declarations:
                        disarming_assignments.append(
                            plain_text + (" (OVERRIDES an earlier truthy value)"
                                          if any(t is True for t, _h, _l in decisions[:-1])
                                          else ""))
        if not present:
            state = "ABSENT"
        elif surface_disagree:
            # ⛔ A per-SERVICE disagreement is a MEASUREMENT, and it is neither of the
            # two answers (`#12549` defect 2): `app=1 / worker=0` must not read `ON` or
            # `OFF`, because which one it "is" would depend on the order the services
            # were written in. It is stated per service and holds the row.
            state = "DISAGREE"
        elif surface_hits:
            # ⛔ A HIT is a POSITIVE measurement: this surface demonstrably arms the
            # flag, because a file the walk READ assigned it a truthy value. An
            # unreadable SIBLING file adds uncertainty about the files it could not
            # read; it cannot un-measure an assignment the walk did read. Letting
            # UNMEASURED supersede ON dropped a measured hit out of `armed` entirely,
            # which then let the hold note publish "no surface the walk could READ arms
            # it" over a root it had just read arming it (fresh review of PR #12016,
            # P3). The unreadable file is still reported — in `unreadable:` and in this
            # surface's own `UNMEASURED` accounting below — so nothing is hidden.
            state = "ON"
        elif surface_unreadable or surface_indeterminate:
            # A file this walk could not read could arm the flag, so "present and
            # silent" would be a claim about a surface half of which was never
            # read. UNMEASURED is the only honest state — never a quiet OFF. The
            # same holds for an assignment whose VALUE the walk could not resolve
            # (`${OTHER}`), added by `#12022`.
            state = "UNMEASURED"
        else:
            state = "OFF"
        # Per FILE, so one armed build file cannot hide a silent sibling: the
        # deployment reading below is computed at this granularity, not at the
        # surface root's.
        file_states = {
            posix: {"state": "ON" if surface_file_hits.get(posix) else "OFF",
                    "hits": surface_file_hits.get(posix, [])}
            for posix in surface_searched
        }
        # A RESOLVED channel's verdict REPLACES the line-derived one for its files:
        # there is no line reader to disagree with, and `DISAGREE` is a state the line
        # machinery cannot express (a file is not one service).
        for posix, channel_state in channel_states.items():
            file_states[posix] = {"state": channel_state,
                                  "hits": surface_file_hits.get(posix, [])}
            resolved_channels[posix] = channel_readings[posix]
        for posix in surface_unreadable:
            file_states[posix] = {"state": "UNMEASURED", "hits": []}
        # ⛔ An INDETERMINATE assignment is UNMEASURED, not silent: the file assigns
        # the flag something this walk cannot read, so "declares no gate" would be
        # a claim about half an assignment — the unreadable-file doctrine, one line
        # down (#12022). It only downgrades a file the walk did NOT read arming it.
        for posix in surface_indeterminate:
            if file_states.get(posix, {}).get("state") != "ON":
                file_states[posix] = {"state": "UNMEASURED", "hits": []}
        # ⛔ …but an ATTRIBUTE-level indeterminate is NEVER overridden, not even by a
        # later hit. `set -a` / `true && set +a` / `FLAG=1` and `export FLAG=1` /
        # `true && export -n FLAG` / `FLAG=1` both read `ON` under the rule above while
        # bash exports NOTHING: the conditional decides whether the later assignment is
        # exported at all, so the later hit's truthiness is exactly what is unknown. A
        # false ARM in the row's certification direction, and the declared bound's own
        # "the FILE is held UNMEASURED" sentence was false without this (fresh review of
        # `#12902`, P1).
        for posix in surface_attribute_indeterminate:
            retracted_hits.extend(file_states.get(posix, {}).get("hits", []))
            file_states[posix] = {"state": "UNMEASURED", "hits": []}
        # ⛔ AND THE SURFACE REDUCTION ABOVE RAN BEFORE THAT OVERRIDE, so it still published
        # the retracted hit: `entrypoint=ON`, `armed: ['entrypoint']` and
        # `set ON in: ['entrypoint.sh: …=1']` beside `files: UNMEASURED` — one reading
        # publishing and retracting the same hit in the same sentence, which is the
        # failure mode the override was written for, left one layer up. A retracted hit is
        # not a hit, so it comes out of `surface_hits` AND out of the global `hits` the
        # top-level `files`/`on` fields are built from, and the state is re-reduced from
        # what is LEFT (fresh review of `#12902`, P2).
        if retracted_hits:
            gone = set(retracted_hits)
            surface_hits = [hit for hit in surface_hits if hit not in gone]
            hits = [hit for hit in hits if hit not in gone]
            state = "ON" if surface_hits else "UNMEASURED"
        per_surface[rel] = {"state": state, "hits": surface_hits,
                            "files": file_states,
                            "searched": surface_searched,
                            "unreadable": surface_unreadable,
                            "disagreeing": sorted(surface_disagree),
                            "indeterminate": sorted(set(surface_indeterminate))}

    def _rels(state: str, pool: tuple[str, ...]) -> list[str]:
        return [rel for rel in pool if per_surface[rel]["state"] == state]

    # ⛔ The deployment population is the FILES, not the roots: `Dockerfile` reads
    # two build files in this tree, and "every existing deployment surface armed"
    # must mean every IMAGE and every compose file — not every filename literal.
    deployment_files: dict[str, str] = {}
    for rel in DEPLOYMENT_SURFACES:
        for posix, entry in per_surface[rel]["files"].items():
            deployment_files[posix] = entry["state"]
    deployment_present = [posix for posix, state in deployment_files.items()
                          if state != "ABSENT"]
    deployment_unmeasured = [posix for posix in deployment_present
                             if deployment_files[posix] == "UNMEASURED"]
    # ⛔ The COMPUTED population (`#12549`), and the channels it could not read. A
    # discovered manifest carrying a process environment with no reader here HOLDS the
    # row: "every deployment file is armed" over a population this walk did not
    # enumerate is the `#12022` claim, one channel over.
    discovery = discover_deployment_channels()
    unread_channels = discovery["unread"]
    deployment = {
        "surfaces": list(DEPLOYMENT_SURFACES),
        "files": deployment_files,
        # The CHANNEL each file speaks for — the reader applied to it — so a reader
        # of the note can see the walk covered a TOML `[env]` table and a shell
        # `export`, not only compose maps and Dockerfile `ENV` (#12022).
        "channels": {
            posix: ("toml:[env]" if posix.endswith(".toml") else
                    "shell:export" if posix.endswith(".sh") else
                    "compose" if (posix.startswith("docker-compose")
                                  or posix.startswith("compose.")
                                  or posix in ("compose.yaml",
                                               "compose.yml")) else
                    "dockerfile")
            for posix in deployment_present
        },
        # MEASURED, not asserted: the compose→image build edge the per-file caveat
        # names (`#12070` item 3).
        "builds_from": _compose_build_refs(),
        "present": deployment_present,
        "armed": [p for p in deployment_present if deployment_files[p] == "ON"],
        "silent": [p for p in deployment_present if deployment_files[p] == "OFF"],
        # ⛔ NEITHER armed nor silent, and published as a THIRD bucket so nothing has to
        # coerce it (`#12549` defect 2): the file's services disagree about the value.
        "disagreeing": [p for p in deployment_present
                        if deployment_files[p] == "DISAGREE"],
        "absent": _rels("ABSENT", DEPLOYMENT_SURFACES),
        "unmeasured": deployment_unmeasured,
        # ── the COMPUTED channel population (`#12549`) ──
        "discovery": discovery,
        "unread_channels": unread_channels,
        # The per-file, per-SCOPE verdicts — `ON`/`OFF`/`DISAGREE` at file level is the
        # reduction; this is the evidence it was reduced FROM.
        "resolved": resolved_channels,
        # ⛔ The two channels phase 1 does NOT convert, one declared row each: the shape
        # it cannot see and why. A bound that is PUBLISHED is a bound; one that lives in
        # a comment is a promise nobody can falsify.
        "declared_bounds": [dict(row) for row in DECLARED_CHANNEL_BOUNDS],
        # ⛔ The two DISARMING directions carried WITH the deployment reading, so the
        # caveat that speaks about them can vary with THIS tree rather than printing a
        # constant sentence a test cannot distinguish from an empty one.
        "unset_declarations": list(unset_declarations),
        "disarming_assignments": list(disarming_assignments),
        # MEASURED requires at least one deployment surface FILE to exist, every
        # existing one to be READABLE, and every RUNTIME-RELEVANT assignment of the
        # flag in it to be RESOLVABLE: a tree that ships no deployment config cannot
        # answer "what does a deployment get", and neither can one whose flag line the
        # walk could not read (`${OTHER}`). Both are UNMEASURED — never a pass, and
        # never a `False` that blames the product. ⛔ A build-time `ARG` is NOT
        # runtime-relevant: it is reported in `outside_runtime` and does not hold the
        # file at UNMEASURED, so an unresolvable `ARG` leaves `measured` True — which
        # is the `not deployment_unmeasured` expression this comment describes.
        "measured": (bool(deployment_present) and not deployment_unmeasured
                     and not unread_channels),
    }
    deployment["on"] = (deployment["measured"] and not deployment["silent"]
                        and not deployment["disagreeing"]
                        and not deployment_unmeasured)

    return {"on": bool(hits), "files": hits, "searched": searched,
            "mentions": mentions, "unreadable": unreadable,
            # Reported, never silently dropped: how many assignment-shaped lines
            # were DOCUMENTATION inside a block scalar (`note:`, `description:`, …)
            # rather than a setting. An assignment inside an EXECUTED workflow
            # `run:` body is not counted here — it is a setting, and it is
            # allowed to move `on`.
            "documented_only": documented_only,
            # Reported, never silently dropped — see the declarations above.
            "indeterminate": indeterminate,
            "outside_runtime": outside_runtime,
            "unset_declarations": unset_declarations,
            "disarming_assignments": disarming_assignments,
            "surfaces": list(CONFIG_SURFACES),
            "per_surface": per_surface,
            "armed": _rels("ON", CONFIG_SURFACES),
            "silent": _rels("OFF", CONFIG_SURFACES),
            "disagreeing": _rels("DISAGREE", CONFIG_SURFACES),
            "absent": _rels("ABSENT", CONFIG_SURFACES),
            "unmeasured": _rels("UNMEASURED", CONFIG_SURFACES),
            "deployment": deployment}


def deployment_unmeasured_causes(deployment: dict, shipped: dict) -> list[str]:
    """WHY the deployment reading is `UNMEASURED` — the causes, split by measurement.

    ⛔ **ONE helper, called by BOTH notes** (`#12549` defect 1, and the same reason
    `#12054` factored `per_file_scope_note`): row 1's hold note printed the whole
    `deployment["unmeasured"]` bucket as *"unreadable {…}"*, but that bucket also
    contains files the walk **read successfully** whose last assignment it could not
    resolve (`surface_indeterminate`). So a reader was sent to chase a permissions or
    size problem on a file with none — a published cause the run had not measured,
    which is the same defect class as the compose claims this lane removes.

    The three causes are different facts and are named separately:

    * a file the walk could not READ (I/O error, oversize) — `shipped["unreadable"]`;
    * a file it read whose value it could not RESOLVE (`${OTHER}`, a computed `unset`
      name, a resolver that refused) — everything else in `deployment["unmeasured"]`;
    * a deployment CHANNEL this module has no reader for at all
      (`deployment["unread_channels"]`) — a manifest that carries a process
      environment and was discovered but not walked (`#12549` item 3).
    """
    unmeasured = deployment.get("unmeasured") or []
    unreadable_set = set(shipped.get("unreadable") or ())
    unreadable_files = [posix for posix in unmeasured if posix in unreadable_set]
    unresolved_files = [posix for posix in unmeasured if posix not in unreadable_set]
    causes: list[str] = []
    if unreadable_files:
        causes.append(
            f"UNREADABLE deployment file(s) {unreadable_files} — an unread file "
            "could arm the gate")
    if unresolved_files:
        causes.append(
            f"deployment file(s) this walk cannot RESOLVE {unresolved_files} — the "
            "value could arm OR disarm the gate and the walk cannot read which (see "
            "`indeterminate assignments`)")
    unread_channels = deployment.get("unread_channels") or []
    if unread_channels:
        causes.append(
            "deployment CHANNEL(S) this walk has no reader for "
            + ", ".join(f"{entry['path']} ({entry['reason']})" for entry in unread_channels)
            + " — a channel it did not enumerate makes 'every deployment file' a "
            "claim about a population it never walked")
    return causes


def per_file_scope_note(deployment: dict) -> str:
    """The ONE statement of what a PER-FILE deployment reading is, and is not.

    ⛔ ONE string, called by BOTH notes (`shipped_default_note`'s OFF branch and
    row 1's hold note), because `#12054` is what two spellings of the same
    inference cost: the hold note said *"a deployment built from them runs with the
    rule off"* while the sibling note 500 lines above had already been corrected
    to *"a deployment built from that file ALONE runs with the gate OFF … a compose
    file that builds from an image build file INHERITS that image's `ENV`"* — so one
    file stated two opposite standards for one inference and a reader could not
    tell which was the tool's position. Factoring it is `#12054`'s "better still":
    there is now one string, so the two notes cannot drift apart again.

    ⛔ The leading clause is the PER-FILE fact, never a deployment consequence that
    a parenthetical then retracts (`#12070` item 4): a reader quotes the leading
    clause. ⛔ AND THE DEPLOYMENT STATEMENT IS BOUNDED, not absolute (fresh review of
    PR #12474, P2): compose `environment:` ADDS TO or OVERRIDES the image's `ENV`, so
    inheritance can ADD an arm — and the two directions that can TAKE IT AWAY are an
    entry that fixes NO VALUE (a shell `unset`; a compose entry with no value, which
    compose resolves to `null` and therefore DOES fix — it passes the ambient value
    through when the deploying host exports one and CLEARS an inherited one when it does
    not; MEASURED both ways with `docker build`/`docker run`, and an earlier revision of
    this paragraph said flatly "NOT an unset", which the clearing half falsifies) and a
    NON-truthy value (which OVERRIDES it). Neither is modelled here; both are REPORTED
    (`unset_declarations`, `disarming_assignments`) and named in the sentence this
    function returns, which is the only honest form — an earlier draft said "never
    unsets it, so inheritance can only ADD an arm", which the function five lines below
    falsified.

    ⛔ The build edge is MEASURED (`deployment["builds_from"]`, read from each
    compose file's `build:`/`dockerfile:`), not assumed (`#12070` item 3): before
    that, this qualification named an edge no reader had ever checked on the tree
    it described, and no fixture could express it.
    """
    edges = deployment.get("builds_from") or {}
    files = deployment.get("files") or {}
    if "builds_from" not in deployment:
        # ⛔ ABSENT IS NOT EMPTY (fresh review of PR #12474, P3): a reading that did not
        # carry the measurement must not publish "no compose file declares a build:"
        # — that is the `#12016` `False`-for-UNMEASURED defect, one field down.
        edge_note = (
            "; build edge: UNMEASURED — this reading carries no `builds_from`, so "
            "'no compose inheritance' is NOT a claim it makes")
    elif edges:
        edge_note = "; measured build edge(s): " + ", ".join(
            f"{compose} BUILDS from {image}"
            + (" (that image is OUTSIDE the walked population, so its arm state is "
               "NOT reported here)" if image not in files else "")
            for compose, images in sorted(edges.items())
            for image in ([images] if isinstance(images, str) else images))
    else:
        edge_note = ("; measured build edge(s): none — no compose file in this tree "
                     "declares a `build:`/`dockerfile:` that names an image build file")
    unsets = len(deployment.get("unset_declarations") or ())
    overrides = len(deployment.get("disarming_assignments") or ())
    # ⛔ A DISARMING DECLARATION INSIDE A `DISAGREE` FILE IS A PER-SERVICE FACT, NOT A
    # PER-FILE LAST WORD (`#12902` fresh review, P2). `#12549` defect 2 made a compose
    # file's verdict per SERVICE, so on such a file there IS no per-FILE last word to
    # state: the truthy value PROSPERS in the service that carries it. Publishing the
    # `LAST of them by … FILE order` narrative over it made ONE note say two opposite
    # things — that clause, and four clauses later *"compose defines no override
    # relation between two services"* (measured on
    # `{'docker-compose.yml': 'DISAGREE'}` with `app=1` / `worker=0`). Split the
    # population by the STATE of the file each declaration lives in, so each half is
    # described by the rule that actually decided it.
    _files_by_state = deployment.get("files") or {}

    def _disarmed_state(entry: object) -> str | None:
        return _files_by_state.get(str(entry).split(":", 1)[0])

    overrides_service = sum(
        1 for entry in (deployment.get("disarming_assignments") or ())
        if _disarmed_state(entry) == "DISAGREE")
    # ⛔ BOTH HALVES NEED THE SPLIT, and the previous round's dismissal of the `unset`
    # half was wrong on the wording: the clause it points at says *"scored as the file's
    # last word where it is last"* — that IS a per-FILE claim, and a `DISAGREE` file has
    # no single last word (`#12902` fresh review, P2). Left undivided, ONE published
    # sentence asserted the per-FILE rule for the value-less entry and its negation for
    # the disarming value four clauses later — measured on a `DISAGREE` compose file
    # carrying both `app: TORTOISE_EMBED_GATE:` and `worker: … "0"`.
    unsets_service = sum(
        1 for entry in (deployment.get("unset_declarations") or ())
        if _disarmed_state(entry) == "DISAGREE")
    disarm = ""
    if unsets or overrides:
        parts = []
        if unsets:
            # ⛔ QUALIFIED BY ORDER, like the overrides part: an unset declaration only
            # DISARMS the file when it is the file's LAST word. A LATER truthy assignment
            # leaves the arm standing, and the per-surface line above then reads the file
            # `ON` — so an unqualified "this tree DISARMS it" contradicted the state the
            # same note had just printed (fresh review of PR #12474, P2, measured).
            per_file_unsets = unsets - unsets_service
            if per_file_unsets:
                parts.append(
                    f"{per_file_unsets} declaration(s) that fix NO VALUE for it (a shell "
                    "`unset`, or a compose entry with no value — which compose resolves to "
                    "`null`, passing the ambient value through and CLEARING an inherited "
                    "one when the host supplies none) — scored as the file's last word "
                    "where it is last, and a LATER truthy assignment leaves the arm "
                    "standing")
            if unsets_service:
                # ⛔ NO "the file's last word" HERE: within a `DISAGREE` file the entry
                # fixes no value for ITS service only, and the other services keep theirs
                # (`#12902` fresh review, P2).
                parts.append(
                    f"{unsets_service} declaration(s) that fix NO VALUE for it IN THE "
                    "SERVICE(S) THAT CARRY THEM — a PER-SERVICE fact, never a per-FILE "
                    "last word (an entry with no value passes the ambient value through "
                    "and CLEARS an inherited one in THAT service, leaving the values the "
                    "other services fix standing)")
        if overrides:
            per_file = overrides - overrides_service
            if per_file:
                parts.append(
                    f"{per_file} value(s) leave it OFF — the LAST of them by compose "
                    "override or by FILE order (an earlier truthy assignment does not "
                    "survive a later non-truthy one)")
            if overrides_service:
                # ⛔ NO FILE-ORDER CLAIM HERE: the file these sit in has no single
                # verdict to be last in (`#12902` fresh review, P2).
                parts.append(
                    f"{overrides_service} value(s) that leave it OFF — a PER-SERVICE "
                    "fact, never a per-FILE last word (the truthy value PROSPERS in the "
                    "service that carries it; compose defines no override relation "
                    "between two services)")
        # ⛔ THE LEADING CLAUSE IS THE ONE A READER QUOTES, so it states what this tree's
        # files actually END as — the ORDER qualification above is a subordinate clause and
        # did not stop "and this tree DISARMS it in 1 declaration(s)" from being printed
        # beside a per-file line reading that same file `ON`. Measured shape: a compose
        # `environment: [- FLAG, - FLAG=1]` REPORTS the value-less entry and ends `ON`, so a
        # tree whose only disarmed file is a SILENT sibling published a false cause for its
        # own OFF — the retracted-consequence shape this module forbids everywhere
        # (fresh review of PR #12474, the falsifier the ORDER fix lacked).
        # ⛔ And a file being `OFF` is not the same as a DECLARATION having disarmed it: the
        # fixture that falsified the previous wording had the unset in a file that ends `ON`
        # and an unrelated SILENT sibling — so "this tree DISARMS it in 1 declaration(s)"
        # attributed the sibling's silence to a line the walk had just read deciding the
        # other way. Attribute by PATH, and only where that file really ends unarmed.
        files_by_state = deployment.get("files") or {}
        declared_paths = {str(entry).split(":", 1)[0]
                          for entry in list(deployment.get("unset_declarations") or ())
                          + list(deployment.get("disarming_assignments") or ())
                          if str(entry)}
        # ⛔ `DISAGREE` counts here too (`#12549`): a file whose services disagree DID
        # publish a non-truthy value, so a declaration inside it is the last word for
        # at least one of its services — and treating it as "not OFF" would silently
        # drop the direction from the caveat.
        disarmed_by_declaration = sorted(
            posix for posix in declared_paths
            if files_by_state.get(posix) in ("OFF", "DISAGREE"))
        # ⛔ AND THE LEAD MUST NOT COLLAPSE A PER-SERVICE DISARM INTO A TREE-WIDE ONE:
        # "this tree DISARMS it" over a `DISAGREE` file states a whole-tree consequence
        # the per-service reading does not support (`#12902` fresh review, P2).
        _all_service = bool(disarmed_by_declaration) and all(
            files_by_state.get(posix) == "DISAGREE"
            for posix in disarmed_by_declaration)
        lead = ("this tree DISARMS it FOR SOME SERVICES ONLY in " if _all_service else
                "this tree DISARMS it in " if disarmed_by_declaration else
                "the disarming direction is REPORTED here but is NOT the last word in "
                "its own file, so it does NOT disarm this tree — see ")
        disarm = ("; ⛔ and " + lead + " and ".join(parts)
                  + " — neither direction is modelled by the per-file arming rule")
    return (
        "this reading is PER FILE and does not model the MERGE: a compose file's "
        "`environment:` mapping ADDS TO or OVERRIDES the image's `ENV`, so a silent "
        "compose file that BUILDS from an ARMED image build file INHERITS that image's "
        "`ENV` — EXCEPT in the two directions that can take the arm away, which this "
        "reading does not model: a NON-TRUTHY value OVERRIDES it, and an entry with NO "
        "VALUE is resolved to `null` (MEASURED), so the FILE fixes no value of its own — "
        "compose passes the ambient value through when the deploying host exports one "
        "and CLEARS an inherited one when it does not, and this reading scores the "
        "file, not the ambient shell)"
        + disarm
        + edge_note
    )


def _channel_scope_note(deployment: dict, posix: str) -> str:
    """The per-service verdicts of ONE resolved channel file, for the row text."""
    reading = (deployment.get("resolved") or {}).get(posix) or {}
    scopes = reading.get("scopes") or {}
    if not scopes:
        return reading.get("reason") or "the resolver produced no scopes"
    parts: list[str] = []
    for scope, detail in sorted(scopes.items()):
        verdict = detail.get("verdict")
        reason = detail.get("reason")
        parts.append(f"{scope}={verdict}"
                     + (f" ({reason})" if reason and verdict != "ARMED" else ""))
    return ", ".join(parts)


def _channel_reader_note(deployment: dict) -> str:
    """WHICH reader answered each channel, and any resolver warning (`#12549`).

    ⛔ Reported, never assumed: the fly channel has TWO resolvers and the one that
    answered is a fact about THIS box (`fly config show` is not installed on every
    lane). A note that named only the intended resolver would be a claim the run did
    not make — the same defect class as calling a read file unreadable.

    ⛔ AND "ANSWERED" MEANS IT SUCCEEDED. Both channels set `resolver` on their
    FAILURE returns too, so a note filtered on `resolver` alone printed
    `answered for THIS tree by: compose=docker compose … config --format json` in the
    SAME string as `CHANNEL UNRESOLVED — … exited 1: …` (fresh review of PR #12902,
    cycle 5, P2, measured on a malformed `docker-compose.yml`). A refusal is reported
    under its own verb, because it is a different fact: the resolver ran and said NO.
    """
    readings = list((deployment.get("resolved") or {}).values())
    declared = ", ".join(f"{name}={reader}" for name, reader in CHANNEL_READERS)
    answered = sorted({(reading.get("channel") or "?",
                        reading.get("resolver") or "?")
                       for reading in readings
                       if reading.get("resolver") and reading.get("ok")})
    refused = sorted({(reading.get("channel") or "?",
                       reading.get("resolver") or "?")
                      for reading in readings
                      if reading.get("resolver") and not reading.get("ok")
                      and reading.get("resolver_refused")})
    # ⛔ A THIRD STATE, because `ok` is false for two different events and only one of
    # them is a refusal (fresh review, cycle 2, P2, measured): a resolver that EXITED 0
    # and printed no model, an unparseable model, or a `services` value this walk cannot
    # read all keep `ok: False`, and in every one of those the RESOLVER did its job —
    # the WALK named the reason. Publishing those as "REFUSED" would be a claim wider
    # than the measurement, in a note whose whole purpose is not to make one.
    unreadable = sorted({(reading.get("channel") or "?",
                          reading.get("resolver") or "?")
                         for reading in readings
                         if reading.get("resolver") and not reading.get("ok")
                         and not reading.get("resolver_refused")})
    if not answered and not refused and not unreadable:
        return declared
    text = declared
    if answered:
        text += "; answered for THIS tree by: " + ", ".join(
            f"{channel}={resolver}" for channel, resolver in answered)
    if refused:
        text += "; ⛔ REFUSED (the resolver declined — absent, crashed or exited " \
                "non-zero — scored UNRESOLVED, not answered) " \
                + ", ".join(f"{channel}={resolver}" for channel, resolver in refused)
    if unreadable:
        text += "; ⛔ UNREADABLE OUTPUT (the resolver exited 0 but the walk could not " \
                "read a model from it — scored UNRESOLVED, not answered) " \
                + ", ".join(f"{channel}={resolver}" for channel, resolver in unreadable)
    warnings = [warning for reading in readings
                for warning in (reading.get("warnings") or ())]
    if warnings:
        text += "; resolver note(s): " + "; ".join(sorted(set(warnings)))
    return text


def _declared_bound_note(deployment: dict) -> str:
    """The channels phase 1 did NOT convert, each with the shape it cannot see.

    ⛔ ABSENT IS NOT EMPTY (`#12016`'s rule, one field over): a reading that carries no
    `declared_bounds` must not print "none", because that is a claim about a
    measurement it never made. It says so instead.
    """
    rows = deployment.get("declared_bounds")
    if rows is None:
        return ("UNMEASURED — this reading carries no declared bounds, so which "
                "channels were NOT converted is not a claim it makes")
    if not rows:
        return "none"
    # ⛔ TWO VERBS, because the two bounds fail in OPPOSITE directions: `cannot see`
    # is an under-report a reader can trust, `reads … WRONG` is a false ARM. Printing
    # the second as the first is the "a sentence wider than the measurement under it"
    # class this probe exists to police (#12978).
    return "; ".join(
        f"{row['channel']} (reader: {row.get('reader', 'line reader')}) "
        f"cannot see {row['cannot_see']}"
        + (f"; ⛔ and it READS {row['reads_wrong']}" if row.get("reads_wrong") else "")
        + f" — {row['why']}"
        for row in rows)


def _discovery_note(deployment: dict) -> str:
    """The COMPUTED deployment population, and every channel it could not read."""
    discovery = deployment.get("discovery")
    if discovery is None:
        return ("UNMEASURED — this reading carries no discovery, so 'every deployment "
                "file' is not a claim it makes")
    types = discovery.get("types") or {}
    counts = ", ".join(f"{name}:{len(paths)}" for name, paths in sorted(types.items()))
    text = f"{len(discovery.get('files') or {})} file(s) across {len(types)} type(s)" \
           f" [{counts or 'none'}]"
    non_env = discovery.get("non_env") or []
    if non_env:
        text += "; recognised as carrying NO environment: " + ", ".join(
            f"{entry['path']} ({entry['reason']})" for entry in non_env)
    unread = deployment.get("unread_channels") or []
    if unread:
        text += "; ⛔ NO READER for " + ", ".join(
            f"{entry['path']} ({entry['reason']})" for entry in unread)
    return text


def shipped_default_note(shipped: dict, flag: str, ambient: bool) -> str:
    """Row 1's `gate enabled by default` note — a PER-SURFACE reading (`#11455`).

    The row used to publish one bool over six surfaces, so an armed TEMPLATE read
    as "the default is on" while the surface a `docker compose up` deployment
    actually consumes set nothing. Every surface is now named with its state, the
    armed/silent split is stated, and the DEPLOYMENT reading is spelled out
    separately — a reader must be able to tell a measured `True` from a sampled one
    without re-running the walk.

    `ambient` is REPORTED here and never folded into the value: a lane's exported
    flag is not a default (that is why `measure()` pins the switches OFF before
    scoring, `#10996`). The value is `shipped["deployment"]["on"]`, which is `True`
    only when every EXISTING deployment FILE arms the flag.

    ⛔ `ambient` is a PARAMETER, not a second `os.environ` read (fresh review of
    PR #12016, P3): re-reading the environment here let the reported value disagree
    with the `embed_gate_enabled()` read the caller scored, and made the argument
    dead. The caller samples both from one place.
    """
    deployment = shipped["deployment"]
    on_by_default = deployment["on"]
    # ⛔ Lead with UNMEASURED when the deployment population could not be read (no
    # deployment file at all, or an unreadable one). Leading with `False` there is
    # the old bool's defect in a new place: `False` is an answer, and this tree
    # cannot give one — a reader lifting the leading value would quote a measurement
    # the run never made (fresh review of PR #12016, P3).
    reported = on_by_default if deployment["measured"] else "UNMEASURED"
    channels = deployment.get("channels") or {}
    per_surface_note = ", ".join(
        f"{rel}={shipped['per_surface'][rel]['state']}" for rel in shipped["surfaces"]
    )
    deployment_surfaces_note = ", ".join(
        f"{posix}={state}" + (f"({channels[posix]})" if posix in channels else "")
        for posix, state in deployment["files"].items()
    ) or "none"
    if not deployment["measured"]:
        if not deployment["present"]:
            deployment_reading = (
                "UNMEASURED — no deployment surface exists in this tree, so there is "
                "nothing a deployment is built from and 'silent' would be an answer "
                "to a question the tree cannot ask"
            )
        else:
            # ⛔ The CAUSES come from ONE helper, shared with row 1's hold note
            # (`#12549` defect 1): the hold note printed the whole `unmeasured` bucket
            # as "unreadable", so a file the walk READ was published as unreadable. Two
            # notes, one split, so they cannot disagree again (`#12054`'s lesson).
            causes = deployment_unmeasured_causes(deployment, shipped)
            deployment_reading = (
                "UNMEASURED — " + "; and ".join(causes)
                + ", so this is NOT a measurement of silence"
            )
    elif deployment.get("disagreeing"):
        # ⛔ A THIRD answer, and it must not be folded into either of the other two
        # (`#12549` defect 2): every service in one of these files is MEASURED, and they
        # do not agree — so "armed" and "not armed" are both false statements about the
        # file, and the two facts must not be collapsed by document order.
        deployment_reading = (
            "PER-SERVICE DISAGREEMENT in "
            + "; ".join(f"{posix}: {_channel_scope_note(deployment, posix)}"
                        for posix in deployment["disagreeing"])
            + " — compose defines no override relation between two services, so this "
            "file cannot be reduced to one verdict"
            # ⛔ A mixed tree must not LOSE the silent half: this sentence is the one a
            # reader quotes, so anything else the reading measured is named beside it
            # rather than left to a later clause.
            + (f"; other deployment file(s) SILENT: {deployment['silent']}"
               if deployment["silent"] else "")
            + (f"; UNMEASURED: {deployment['unmeasured']}"
               if deployment.get("unmeasured") else "")
        )
    elif deployment["on"]:
        deployment_reading = (
            "every deployment file that builds the Tortoise process is armed "
            f"({deployment['armed']})"
        )
    else:
        # ⛔ Lead with the PER-FILE fact and frame the merge as this reading's SCOPE,
        # never as a consequence asserted and then retracted (fresh review of PR #12016,
        # P3 — #12070 item 4 cited the hold note, but this sibling had the same shape):
        # the old wording opened "a deployment built from that file ALONE runs with the
        # gate OFF" and took it back one sentence later, and the leading clause is what
        # a reader quotes. It is not hypothetical here either: `docker-compose.yml`
        # really does set `build.dockerfile: Dockerfile.selfhost`, so a compose
        # deployment CAN carry an image build file's `ENV` today.
        # ⛔ And NOTHING here may scope a DEPLOYMENT reading to `shipped["armed"]` —
        # the ANY-SURFACE root list (`.env.example`, a TEMPLATE) — or negate the sentence
        # above it. The clause that did ("This condition is SCOPED to the surface(s) that
        # arm it … and is NOT a claim about a deployment built from the silent path(s)")
        # named a population that cannot arm a deployment, and told the reader the row
        # says nothing about `docker compose up` — the `#11455` anti-reading, inside the
        # string the probe publishes (fresh review of PR #12016, P2).
        deployment_reading = (
            f"UNARMED deployment file(s) {deployment['silent']} declare no gate of "
            "their own — read from that file ALONE the gate is off; "
            + per_file_scope_note(deployment)
        )
    return (
        f"gate enabled by default: {reported} (ambient "
        f"{flag}={ambient!r}; "
        f"shipped config surface walked: {len(shipped['surfaces'])} "
        f"({', '.join(shipped['surfaces'])}); per surface: {per_surface_note}; "
        f"armed: {shipped['armed'] or 'none'}; silent: {shipped['silent'] or 'none'}; "
        f"absent: {shipped['absent'] or 'none'}; "
        f"deployment surfaces that can arm a deployed process: "
        f"{deployment_surfaces_note} — {deployment_reading}; files read: "
        f"{len(shipped['searched'])}; unreadable: {shipped['unreadable'] or 'none'}; "
        # ⛔ Both lists are REPORTED and neither is silently dropped (#12022): an
        # assignment the walk could not resolve, and an assignment a deployed
        # process never reads (a TOML key outside `[env]`, an unexported shell
        # variable). Naming them is what stops "silent" from covering them.
        f"indeterminate assignments: {shipped.get('indeterminate') or 'none'}; "
        f"assignments a deployed process never reads: "
        f"{shipped.get('outside_runtime') or 'none'}; "
        # ⛔ The no-value direction, named: a shell `unset`, or a compose entry with no
        # value — which the resolver MEASURES as `null`, so compose passes the AMBIENT
        # value through when the deploying host exports one and REMOVES the image's `ENV`
        # when it does not (both measured). This per-file reading scores it as the LAST
        # word where it is last. ⛔ NOT "compose": both channels append here, and
        # a label that named one of them published a shell line as "compose declarations
        # that UNSET it" — a diagnostic naming a neighbour's state (fresh review of PR
        # #12474, P2).
        f"declarations that fix NO VALUE for it (shell `unset` / compose no-value): "
        f"{shipped.get('unset_declarations') or 'none'}; "
        f"values that OVERRIDE it OFF: "
        f"{shipped.get('disarming_assignments') or 'none'}; "
        f"mentioning it: {shipped['mentions'] or 'none'}"
        f"; set ON in: {shipped['files'] or 'none'}; "
        # ⛔ WHICH resolver answered, and which channel was merely DECLARED (`#12549`):
        # a reader must be able to tell a value `docker compose config` produced from one
        # a line reader guessed, and to see the two channels phase 1 did not convert.
        f"channel readers: {_channel_reader_note(deployment)}; "
        f"channels NOT converted (declared bounds): {_declared_bound_note(deployment)}; "
        f"computed deployment population: {_discovery_note(deployment)})"
    )


#: ── The product's declared writer register (#11444) ───────────────────────
#: `#11085` (PR `#11269`) landed `tortoise/embed_writer_register.py` and RECORDED reading (b)
#: on `#11085`: *"Every embedding writer must route through the gate or be a named, accepted
#: exception in the product; the register is what makes (b) true rather than stated."* This
#: instrument could not see it: it named the register in three comments and never read it, so
#: every writer the product had CLASSIFIED was still reported as *"no recognised producer
#: call"* — a named `exempt` writer and a real `bypass` were the same string to the grader, and
#: `#5090` DoD row 1 was structurally unreachable at `MET`.
#:
#: The fix is the field's settled shape, not a bespoke one: **policy as declared data, read by
#: the instrument** (OPA, *Philosophy*: policy must be decoupled from the service "so that the
#: people responsible for policy can read, write, analyze, version, distribute, and in general
#: manage policy separate from the service itself"). The register is that declaration, and the
#: field's second half is respected too: a declaration is a SUPPLEMENT to the engine's own
#: derivation, never a replacement, so the over-inclusive AST enumeration is still printed.
#:
#: ⛔ **WHAT A REGISTER EDIT CAN AND CANNOT BUY — the exact contract, because the loose version
#: of this paragraph was a lie for the case that matters.**
#:
#: * A name with **no writer behind it in the scored population** is STALE and HOLDS the row
#:   (same contract ESLint's *Bulk Suppressions* enforces with a non-zero exit on an unused
#:   suppression). A name for a writer **the product does not have** is stale; so is a name
#:   whose writer has since been FIXED to route through the gate, or that discovery classes
#:   `gated`/`producer`/`duplicate` — all of them outside the population a declaration is OWED
#:   for, so delete the entry then: an unused exemption is a stale one. Naming a LIVE
#:   outside-gate writer is a different case — the LAST bullet — and that one greens the row.
#: * A name with **no admissible class** (``bypass``, or a class outside the vocabulary) HOLDS
#:   the row as a DEFECT, and so does one carrying no owning issue.
#: * A `recognised_producer` claim is CORROBORATED: the writer's own body must reach one of the
#:   seams the register exports (`route_calls()`), matched **by callee NAME** — the register
#:   exports names, not objects, the same qualifier the register's own docstring carries for its
#:   `gated` class — or the claim is refused and the writer stays unrecognised.
#: * A `reason` must cite the writer ITSELF, not another function's evidence.
#: * ⛔ **Naming a LIVE writer that discovery does find outside the gate DOES green the row — by
#:   class choice, `exempt` included.** That is reading (b): *"a named, accepted exception in
#:   the product"* IS the acceptance, so an instrument that refused it would be reopening the
#:   owner's recorded decision. Nothing here corroborates an `exempt` entry beyond its citation,
#:   because "this writer does not store a live vector" (or "stores one under a ruling") is a
#:   product judgement the instrument cannot re-derive. **Consequence a reader must carry:**
#:   `MET` on this row means *"every writer discovery finds outside the gate is gated or
#:   NAMED"* — never *"no writer bypasses"*. `tortoise/embed_writer_register.py` is product code
#:   that needs review; it is not a suppression file anyone may append to.
#:
#: ⛔ What this does NOT close, stated rather than implied: an `exempt` declaration for a writer
#: that stores a live vector through a shape discovery cannot decide (data flow —
#: `UNDECIDABLE_WRITE_SHAPES`) is indistinguishable to this instrument from a correct one. That
#: residual is the register's own declared scope and `#11086`'s seam. ⛔ And a residual on the
#: OTHER side of this row, which the register's own docstring refuses to let `MET` absorb: a
#: writer discovery classes `gated` (`tortoise.sdk::create_point`, `::update_point`) may still
#: store a caller-supplied `embedding` VERBATIM by a recorded decision (PR `#3018` review P2).
#: This row measures the WRITER population; it never claims every stored vector was decided by
#: the rule. `ROW_SCOPE_NOTE` carries that sentence into the row's own evidence.
REGISTER_MODULE = "tortoise.embed_writer_register"

#: An owning issue reference — the register's `load()` enforces `^#\d+$`; `fullmatch` here accepts
#: the same set minus a trailing newline, i.e. it is STRICTER (fail-closed: the entry is simply not
#: credited), and the instrument re-checks it rather than inheriting an invariant it does not test.
_OWNER_ISSUE_RE = re.compile(r"#\d+")

#: A Cypher label's SHAPE — the same shape `register.load()` enforces, re-checked at the READ
#: boundary for the same reason `_OWNER_ISSUE_RE` is: an injected or tampered declaration must be
#: graded by the instrument, not trusted because the product's own validator would have refused it.
_STORE_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: The residual a `MET` on this row does NOT absorb — emitted with the row, so a reader quoting
#: the verdict cannot read it as "no vector is stored that the rule did not decide".
ROW_SCOPE_NOTE = (
    "scope: this row measures the WRITER population, not every stored vector — a "
    "`gated` writer may still store a caller-supplied vector VERBATIM "
    "(`tortoise.sdk::create_point` / `::update_point`, the recorded `#5004`/PR #3018 "
    "decision), which no register declaration closes"
)


def route_calls() -> tuple[str, ...]:
    """The recognised-producer SEAMS, read from the register that DEFINES the class.

    ⛔ Not a tuple held here. `recognised_producer` is a claim about a ROUTE, and the register
    exports the seams that claim means (`RECOGNISED_PRODUCER_SEAMS`). A copy in this file would
    be a second spelling of the class's own definition, and it drifts in the FALSE-HOLD
    direction: a seam added to the register would leave every correct declaration reading as
    uncorroborated, holding a row on a correct tree — the opposite of the defect `#11444` fixes.
    """
    from tortoise import embed_writer_register as register

    return tuple(register.RECOGNISED_PRODUCER_SEAMS)


def _normalise_seam(module: str) -> str:
    """A citation's module in ONE spelling: `tortoise.projection`.

    The register keys a writer by its DOTTED module while its prose cites the
    file (`tortoise/projection/__init__.py`). Both name the same module —
    `_module_name` in this file already decides that a package's module **is**
    the package — so BOTH sides are normalised: the citation (`_cited_seams`) and
    the declared KEY (`_normalise_declared_keys`). Normalising only the citation made a key
    written in the path spelling report as `stale` AND as `undeclared` at once, i.e.
    blamed the product for declaring a writer it had declared.
    """
    return module.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def _cited_seams(reason: str) -> set[tuple[str, str]]:
    """Every `module::symbol` citation in ``reason`` — LINEAR in the text's length.

    ⛔ Deliberately not a regex over the whole string: `[\\w./]+?\\.py|…::\\w+` backtracks
    quadratically on text with no `::` at all (measured on the earlier pattern: 0.30 s at
    5 kB, 5.1 s at 20 kB), and `reason` is a hand-written field with no bound. This walks the
    separators once, so a pasted log in a `reason` costs its own length and nothing more.
    """
    seams: set[tuple[str, str]] = set()
    index = reason.find("::")
    while index >= 0:
        start = index
        while start > 0 and (reason[start - 1].isalnum() or reason[start - 1] in "_./"):
            start -= 1
        end = index + 2
        while end < len(reason) and (reason[end].isalnum() or reason[end] == "_"):
            end += 1
        module, symbol = reason[start:index], reason[index + 2:end]
        if module and symbol and (module[0].isalpha() or module[0] == "_"):
            seams.add((_normalise_seam(module), symbol))
        index = reason.find("::", index + 2)
    return seams


def declared_writers() -> dict[str, dict]:
    """The PRODUCT's declaration, read from `tortoise/embed_writer_register.py`.

    ``{module::symbol: {"cls", "owner_issue", "reason", "stores"}}``, the TEXT fields COERCED to
    text so a malformed entry becomes a NAMED violation instead of a `TypeError` that aborts all
    four rows (which `main()`'s exit contract could not tell from "a row was NOT MET"). ⛔ ``stores``
    is passed through UNINTERPRETED and uncoerced (`#11492`): it is the one field whose shape is
    the declaration's answer, so the reader that grades it must see the raw value — a reader that
    coerced it would turn a malformed declaration into a plausible one. Keys are normalised by
    :func:`_normalise_declared_keys`, one layer up.

    Imported LAZILY and read-only: the register is a leaf module (standard library only), so this
    read cannot enter the `projection → pack_state → sdk → projection` import cycle. ⛔ The pin for
    that leaf property (`test_the_register_imports_without_entering_the_projection_cycle`) was
    deleted with `tests/test_embed_writer_register.py` by `#14948` (wave 2): the claim is now
    asserted by nothing, so it rides on review.

    ⛔ This function READS a declaration; it never derives one. A writer's class is a product
    decision with an owning issue — an instrument that guessed it would be the second rule set
    §12.2a forbids. It must never answer `{}` for a register it could not read: an empty mapping
    renders every outside-gate writer `undeclared` and blames the product for the instrument's
    own failure.
    """
    from tortoise import embed_writer_register as register

    return {
        str(key): {
            "cls": str(getattr(record, "cls", "") or ""),
            "owner_issue": str(getattr(record, "owner_issue", "") or ""),
            "reason": str(getattr(record, "reason", "") or ""),
            "stores": getattr(record, "stores", None),
        }
        for key, record in register.EMBED_WRITER_CLASSES.items()
    }


def _normalise_declared_keys(raw: dict[str, dict]) -> dict[str, dict]:
    """Every declaration keyed by the NORMALISED `module::symbol` — one key per writer.

    ⛔ The register admits two spellings for a seam (`tortoise.projection::_apply_one` and
    `tortoise/projection/__init__.py::_apply_one`) because `_cited_seams` does. Normalising
    only the CITATION side — the first version — made a key written in the path spelling report
    as `stale` AND as `undeclared` at once, for the SAME live function: the row blamed the
    product for not declaring a writer it had declared, and named two symptoms of one spelling.

    Two keys that normalise to one writer RAISE rather than let the later one silently win — the
    register's `load()` refuses a duplicate string key, and this is the same refusal one
    normalisation later. `register_audit` turns it into a named UNMEASURED hold.
    """
    out: dict[str, dict] = {}
    spelled: dict[str, str] = {}
    for key, entry in raw.items():
        module, _, symbol = str(key).partition("::")
        if not module or not symbol:
            raise ValueError(f"{key!r} is not a `module::symbol` key")
        normalised = f"{_normalise_seam(module)}::{symbol}"
        if normalised in out:
            raise ValueError(
                f"{key!r} and {spelled[normalised]!r} both name {normalised!r} — two "
                "spellings of ONE writer, so a lookup keyed by the normalised form would "
                "silently keep one of them"
            )
        spelled[normalised] = str(key)
        out[normalised] = entry
    return out


def register_audit(outside_gate: dict[str, dict]) -> dict:
    """Everything row 1 reports about the register, behind ONE failure boundary.

    ``outside_gate`` is the population a declaration is owed for (`unresolved_write` ∪
    `ungated`). Three sets partition it and cannot overlap; a fourth is disjoint from it:

    * ``undeclared`` — outside the gate, not named (HOLDS);
    * ``violations`` — named, but a claim it does not support (HOLDS): an inadmissible class, no
      owning issue, a `reason` that does not cite the writer, or a route the body does not make;
    * ``credited`` — named and corroborated, or named as `exempt` (reading (b));
    * ``stale`` — named but NOT in the outside-gate population at all (HOLDS: the writer is
      gone or renamed, its module is one the walk skips, its module would not parse, or it now
      ROUTES THROUGH THE GATE — the fix landing, or `gated`/`producer`/`duplicate` to discovery —
      any of which means the declaration is no longer owed and must be deleted, because an
      unused exemption is a stale one).

    A malformed register raises rather than answering, so the caller can hold the row as
    UNMEASURED; the alternative — a partial answer — reads as the product declaring nothing.
    """
    declared = _normalise_declared_keys(declared_writers())
    undeclared = sorted(set(outside_gate) - set(declared))
    stale = sorted(set(declared) - set(outside_gate))
    violations: dict[str, list[str]] = {}
    for writer in sorted(set(declared) & set(outside_gate)):
        why = declaration_violations(writer, declared[writer], outside_gate[writer])
        if why:
            violations[writer] = why
    return {
        "declared": declared,
        "undeclared": undeclared,
        "stale": stale,
        "violations": violations,
        "credited": sorted((set(declared) & set(outside_gate)) - set(violations)),
        "bypass_declarations": sorted(
            w for w, entry in declared.items() if entry["cls"] == CENSUS_BYPASS
        ),
    }


def declaration_violations(
    writer: str, entry: dict, writer_info: dict | None = None
) -> list[str]:
    """Why ``writer``'s declaration is NOT credited — empty list = credited.

    ⛔ The register's entries are HAND-WRITTEN names (`_DECLARATIONS`). Four things are
    checked, and it is worth being exact about what each one buys, because the loose version of
    this docstring claimed corroboration for an `exempt` entry that nothing corroborates:

    1. **self-citation** — the `reason` must cite the writer itself (`module::symbol`). The
       register's own test requires only *a* resolvable citation, so an entry parked on another
       function's evidence passes there and is refused here. This checks that the author
       LOOKED at this writer, not that the claim is true.
    2. **route corroboration, `recognised_producer` ONLY** — that class claims the writer reaches
       the canonical clause builder or the `#5008` session producer (`route_calls()`). If its own
       body makes no such call **by callee NAME** (the register exports names, not objects — the
       same qualifier its own docstring carries for the `gated` class), the claim is contradicted
       and the writer stays unrecognised.
       ⛔ There is NO equivalent for `exempt`, by construction: "stores no live vector" or
       "stores one under a ruling" is a product judgement that needs data flow to falsify, which
       this instrument refuses to guess at (`UNDECIDABLE_WRITE_SHAPES`). An `exempt` declaration
       is accepted BY NAME — that is reading (b), and the reason the register is product code.
    3. **an admissible class** — `bypass` (or anything outside the vocabulary) is a defect the
       instrument can NAME, never an exemption. `#11085`'s `load()` refuses to build one.
    4. **an owning issue** — a declaration with no `#<n>` is an acceptance with nothing behind it
       (reading (b) says *"a named, accepted exception"*; the `owner_issue` is the recorded
       acceptance). `load()` enforces the shape too.
       ⛔ Checks 3 and 4 fire on an injected or tampered register as well: the row must not assume
       the register is well-formed.
    """
    out: list[str] = []
    cls = entry.get("cls")
    if cls == CENSUS_BYPASS:
        out.append("declares `bypass` — a DEFECT, never an exemption")
    elif cls not in CENSUS_CLASSES:
        out.append(f"class {cls!r} is outside {CENSUS_CLASSES}")
    if not _OWNER_ISSUE_RE.fullmatch(entry.get("owner_issue") or ""):
        out.append(
            "carries no owning issue (`#<n>`) — an acceptance with no owner behind it is "
            "not an acceptance"
        )
    module, _, symbol = writer.partition("::")
    if (_normalise_seam(module), symbol) not in _cited_seams(entry.get("reason") or ""):
        out.append("does not cite its own `module::symbol` seam in `reason`")
    if cls == CENSUS_RECOGNISED:
        seams = route_calls()
        callees = set((writer_info or {}).get("callees") or ())
        if not callees.intersection(seams):
            out.append(
                "claims a route to a recognised producer "
                f"({', '.join(seams)}) that its own body does not call, by callee NAME"
            )
    return out


def score_rule_bullet() -> Row:
    """Bullet 1 — the rule is stated, is ONE rule set, and is enforced."""
    import tortoise.embed_gate as embed_gate
    import tortoise.value_gate as value_gate

    gate_src = (REPO_ROOT / "tortoise/embed_gate.py").read_text(encoding="utf-8")
    # Stated = the predicate EXISTS, and WIRED = the seam actually calls it.
    # Both are read; a decorative `SEAM` constant is not evidence (review
    # round 3, P3: "the parenthetical is never measured").
    stated_in_gate = "def embedding_verdict" in gate_src
    seam_wired = False
    try:
        import ast as _ast

        seam_src = (REPO_ROOT / "tortoise/embeddings.py").read_text(encoding="utf-8")
        for node in _ast.walk(_ast.parse(seam_src)):
            if (isinstance(node, _ast.FunctionDef) and node.name == "encode_for_row"):
                seg = _ast.get_source_segment(seam_src, node) or ""
                # The ONE flag-gated predicate is `embed_gate.admit` (#16529
                # moved both encode_for_row and embed_gate_allows onto it);
                # accept either spelling so the row tracks the wiring, not a
                # call-site rename.
                seam_wired = ("embed_gate.embedding_verdict" in seg
                              or "embed_gate.admit(" in seg)
                break
    except (OSError, SyntaxError):
        seam_wired = False
    stated = stated_in_gate and seam_wired
    # Identity, not equality: a COPY of the rule set is the drift §12.2a names.
    shared = embed_gate.RULE_SET is value_gate.RULES
    writers = embedding_writers()
    gated = {w: d for w, d in writers.items() if d["kind"] == "gated"}
    ungated = {w: d for w, d in writers.items() if d["kind"] == "ungated"}
    unparsed = [w for w, d in writers.items() if d["kind"] == "unparsed"]
    unresolved_writes = {w: d for w, d in writers.items()
                         if d["kind"] == "unresolved_write"}
    duplicates = [w for w, d in writers.items() if d["kind"] == "duplicate"]
    # ⛔ Two different questions, both asked: the ambient env is what
    # `measure()` deliberately clears (so a lane's shell cannot fake it), and
    # the SHIPPED config is where a default actually lives.
    ambient = embed_gate.embed_gate_enabled()
    shipped = flag_in_shipped_configs(embed_gate.ENV_FLAG)
    # ⛔ `#11455`: the clause is the DEPLOYMENT reading, not `shipped["on"]`. The
    # latter is `True` when ANY shipped surface arms the flag, and on this tree the
    # only surface that armed it was `.env.example` — a template that reaches a
    # container only through an `env_file:` the compose file does not declare —
    # while the surface `docker compose up` DOES use declared nothing. Reading the
    # any-surface bool published "gate enabled by default: True" over a deployment
    # path with the gate off, which is the false-PASS class this instrument exists
    # to prevent (and the reading `#11086` item 4 would have been ticked on).
    deployment = shipped["deployment"]
    # ⛔ And the value IS the deployment reading — `ambient` is REPORTED beside it and
    # deliberately not folded in: a lane's exported flag is not a DEFAULT, which is
    # why `measure()` pins the switches to an explicit OFF before scoring (`#10996`).
    # An `ambient or …` here would let a shell-armed gate publish `enabled by
    # default: True` over a shipped deployment that sets nothing — the `#11455`
    # defect in its other direction.
    on_by_default = deployment["on"]
    # ⛔ The population a DECLARATION is owed for: every writer the rule never sees,
    # `unresolved_write` AND `ungated`. `#14948` (wave 2) deleted the suite that spelled
    # this same tuple (`NEEDS_A_DECLARATION` in `tests/test_embed_writer_register.py`) and
    # measured it in both directions, so the two spellings are now unpinned against each
    # other.
    outside_gate = {**unresolved_writes, **ungated}
    # ⛔ UNMEASURED is not "nothing is declared": an unreadable or malformed register must
    # HOLD the row. Reading it as an empty mapping would render every writer `undeclared` and
    # blame the product for the instrument's own failure — the misattribution shape this file
    # refuses elsewhere. ONE boundary: `register_audit` raises for a register that cannot be
    # read OR shaped, so a corrupted entry becomes a named hold instead of a traceback that
    # aborts all four rows (which `main()`'s exit contract could not tell from "a row NOT MET").
    register_error: str | None = None
    try:
        audit = register_audit(outside_gate)
    except Exception as exc:  # noqa: BLE001, RUF100 — fail-closed, and NAMED
        audit = {"declared": {}, "undeclared": [], "stale": [],
                 "violations": {}, "credited": [], "bypass_declarations": []}
        register_error = f"{type(exc).__name__}: {exc}"
    declared = audit["declared"]
    undeclared = audit["undeclared"]
    stale = audit["stale"]
    violations = audit["violations"]
    credited = audit["credited"]
    bypass_declarations = audit["bypass_declarations"]

    def _note_classes(credited_keys: list[str]) -> str:
        """The class histogram of the CREDITED population — the one the note is about.

        ⛔ Over ``credited``, not over ``declared ∩ outside_gate``: counting an uncredited
        declaration made the line read *"0 of 1 … (recognised_producer=1)"* — asserting a
        class was credited in the same sentence that said none was. Declared-but-not-credited
        is counted SEPARATELY, so the line reconciles either way.
        """
        buckets: dict[str, int] = {}
        for writer in credited_keys:
            # `str(...)`: an entry's class is coerced at the read boundary, and a caller that
            # injects one directly must not turn a histogram into an unhashable-key TypeError.
            cls = str(declared[writer].get("cls") or "?")
            buckets[cls] = buckets.get(cls, 0) + 1
        text = " · ".join(f"{cls}={n}" for cls, n in sorted(buckets.items())) or "none"
        uncredited = len(set(declared) & set(outside_gate)) - len(credited_keys)
        return text + (f" (+{uncredited} declared but NOT credited)" if uncredited else "")

    if register_error:
        register_note = (
            f"#11444 — writers credited from the product register "
            f"({REGISTER_MODULE}): UNMEASURED ({register_error}) — the register "
            "could not be read, so NOTHING is credited and nothing is blamed on "
            "the product"
        )
    else:
        register_note = (
            f"#11444 — writers credited from the product register "
            f"({REGISTER_MODULE}): {len(credited)} of {len(outside_gate)} "
            f"outside-gate writers ({_note_classes(credited)})"
        )
        if credited:
            owners = ", ".join(
                f"{w}={declared[w].get('owner_issue')}" for w in credited
            )
            register_note += f"; owners: {owners}"
        # ⛔ The row's OWN scope, carried WITH the verdict: `MET` here means every writer
        # discovery finds outside the gate is gated or NAMED — never "no vector is stored
        # that the rule did not decide".
        register_note += f"; {ROW_SCOPE_NOTE}"
    # ⛔ Built as locals, never nested inside another f-string: nesting a
    # `'`-delimited f-string inside a `"`-delimited one is PEP 701 **syntax**
    # (`Python-Version: 3.12`), so it cannot be tokenized by the older
    # interpreters this file's `#5128` guard exists to refuse — the guard would
    # be documentary and the file would die before reaching it.
    ungated_at = ", ".join(f"{w} @ {d['at']}" for w, d in sorted(ungated.items()))
    unresolved_at = ", ".join(
        f"{w} @ {d['at']}" for w, d in sorted(unresolved_writes.items())
    )
    violations_at = ", ".join(
        f"{w}: {'; '.join(why)}" for w, why in sorted(violations.items())
    )
    gate_note = shipped_default_note(shipped, embed_gate.ENV_FLAG, ambient)
    notes = [
        f"stated: {stated} (predicate in embed_gate: {stated_in_gate}; "
        f"{SEAM} calls it: {seam_wired})",
        f"one rule set: {shared} (embed_gate.RULE_SET is value_gate.RULES; "
        f"ids={len(value_gate.RULES)})",
        f"write paths reaching the gated seam: {len(gated)} "
        f"({', '.join(sorted(gated)) or 'none'})",
        f"write paths that embed OUTSIDE the gate: {len(ungated)} "
        f"({ungated_at or 'none'})"
        # ⛔ Not a verdict and not a claim about the register: this note reports the
        # PATH. Whether the writer holds the row is decided below, from the register,
        # and says so in its own note (`undeclared` / `credited`).
        + (" — path(s) the gate never sees; each holds this row unless the "
           "product register CREDITS it (a name alone is not enough: the class must "
           "be admissible, the entry must carry an owning issue `#<n>`, the `reason` must "
           "cite the writer, and a `recognised_producer` claim must be corroborated)"
           if ungated else ""),
        gate_note,
        # ⛔ A module that will not parse is a HOLE in the measurement, not a
        # zero: its writers — gated or bypassing — are invisible to every row
        # (this tool's own review, P2).
        f"unparseable modules (hold this row): {sorted(unparsed) or 'none'}",
        # ⛔ A function that writes an embedding with NO recognised producer
        # call is STILL reported: the register is a SUPPLEMENT to this
        # enumeration, never a replacement (`#11444`: *What the fix must
        # preserve*, third bullet — counted/classified, not replaced — and its
        # third Verification checkbox). The register answers *which class* each
        # one is in; it does not remove the population from the evidence.
        f"functions writing an embedding with no recognised producer call: "
        f"{len(unresolved_writes)} — deliberately OVER-INCLUSIVE (it also lists "
        f"repair/backfill helpers and the clause builder itself, because a "
        f"name-level enumeration cannot tell an exemption from a bypass; a "
        f"bypass that reads as exempt is the failure this row exists to "
        f"prevent): "
        f"{unresolved_at or 'none'}",
        register_note,
        f"duplicate writer names (hold this row): {sorted(duplicates) or 'none'}",
    ]
    if undeclared:
        notes.append(
            "undeclared writers (hold this row at PARTIAL — a writer the gate "
            f"never sees that the product does not name): {undeclared}"
        )
    if stale:
        notes.append(
            "stale declarations (hold this row at PARTIAL — a name the outside-gate "
            "population no longer contains: the writer is gone or renamed, its module "
            "is one the walk skips (`tortoise/embeddings.py`), its module would not "
            "parse, or it now ROUTES THROUGH THE GATE (the fix landing) / discovery "
            "classes it `gated`/`producer`/`duplicate` — an unused exemption is a "
            f"stale one, so delete the entry): {stale}"
        )
    if bypass_declarations:
        notes.append(
            "REAL BYPASSES (hold this row at PARTIAL — a bypass is a DEFECT, "
            f"never an exemption): {bypass_declarations}"
        )
    if violations:
        notes.append(
            "uncorroborated declarations (hold this row at PARTIAL — a claim the "
            "entry does not support: an inadmissible class, no owning issue, a "
            "`reason` that does not cite the writer, or a route the body does not "
            "make): "
            f"{violations_at}"
        )
    if register_error:
        notes.append(
            "writer register UNREADABLE or MALFORMED (hold this row at PARTIAL — "
            f"UNMEASURED, never 'nothing declared'): {register_error}"
        )
    # ⛔ `#11455`'s two hold notes. The gate clause is held by `not on_by_default`
    # too, but a hold must NAME its reason: "the gate is off" and "the gate's shipped
    # default could not be read" are different statements, and reporting either as
    # the other is the misattribution this file refuses on the register/census side.
    if not deployment["measured"]:
        # ⛔ THE CAUSE SPLIT, from the SAME helper the gate note calls (`#12549`
        # defect 1). This note used to print the whole `unmeasured` bucket as
        # "unreadable {…}", and that bucket also holds files the walk READ whose value
        # it could not resolve — so a reader was sent to chase a permissions or size
        # problem on a file with none. One helper, two notes: they cannot disagree
        # (`#12054`'s lesson, applied to the cause rather than the inference).
        causes = deployment_unmeasured_causes(deployment, shipped)
        notes.append(
            "shipped default UNMEASURED (hold this row at PARTIAL — the deployment "
            "reading covers "
            f"{deployment['files']}: present {deployment['present'] or 'none'}, "
            f"unmeasured {deployment['unmeasured'] or 'none'}, "
            f"unreadable {shipped.get('unreadable') or 'none'}. "
            + "; and ".join(causes)
            + ". A file that could not be READ is not a file that is SILENT, and a "
              "value that could not be RESOLVED is neither, so the gate clause is "
              "UNMEASURED — never True and never 'the config sets nothing')"
        )
    elif not deployment["on"]:
        # ⛔ FOUR arms now, and the rule is that each one names ONLY what the walk
        # MEASURED (fresh reviews of PR #12016, P2 then P3): an armed DEPLOYMENT file;
        # else an armed non-deployment surface; else an armed-and-UNREADABLE surface;
        # else nothing armed at all. The two middle arms inherit `#11455`, the two
        # later ones are the shapes where "nothing arms it" would be a claim the walk
        # cannot support. A surface that ARMS the flag and is itself a deployment file
        # makes "the surfaces that do arm it do not deploy the container's environment
        # on their own" the `#11455` false claim in its OTHER half — that build DOES
        # carry the flag, and the row is held because this walk reads each file
        # independently and does not model the merge.
        # ⛔ The population this clause interpolates must be the PER-FILE one
        # (`deployment["armed"]`, e.g. `Dockerfile.selfhost`), NOT an intersection
        # with `deployment["surfaces"]` — that list holds surface ROOTS
        # (`DEPLOYMENT_SURFACES` = `docker-compose.yml`/`.yaml`/`Dockerfile`), so the
        # intersection named the CLASS `Dockerfile` and then published "a build that
        # uses one of them carries the flag" over a walk that armed ONE VARIANT.
        # A build from the silent sibling (`docker-compose.yml` really does set
        # `build.dockerfile: Dockerfile.selfhost`) does not carry the flag, so the
        # class wording claimed a wider population than the walk measured — the
        # R7/R10 false-PASS class this PR exists to remove (fresh review of PR
        # #12016, P3). `deployment["armed"]` is also the vocabulary `["silent"]`
        # beside it already uses, so the two halves of the split finally agree.
        armed_deployment_files = deployment["armed"]
        # ⛔ THREE arms, because the else-arm was asserting a state the walk had just
        # measured as ABSENT: on a tree where nothing arms the flag it published "the
        # surfaces that do arm it (none) do not deploy the container's environment on
        # their own" and closed "one armed TEMPLATE is not a shipped default" — naming
        # a set as `none` while still speaking about "the surfaces that do arm it", and
        # asserting a template where zero templates arm the flag. A published
        # diagnostic must name ITS OWN state, not a neighbour's (fresh review of PR
        # #12016, P3). The `#11455` reading moved into the arm where a template really
        # does arm it, which is the only shape it describes.
        if deployment.get("disagreeing"):
            # ⛔ A per-SERVICE DISAGREEMENT comes FIRST, because it is the arm the
            # measured facts actually reach and every sentence below would be FALSE
            # about it (`#12549` defect 2): such a file is neither "silent" (it does
            # arm in one service) nor cleanly "armed", and collapsing it to either is
            # the document-order coin flip this lane removes.
            armed_clause = (
                "the deployment file(s) "
                f"{deployment['disagreeing']} do not agree PER SERVICE — "
                + "; ".join(f"{posix}: {_channel_scope_note(deployment, posix)}"
                            for posix in deployment["disagreeing"])
                + " — compose defines no override relation between two services, so no "
                  "single file verdict is derivable"
            )
        elif armed_deployment_files:
            # ⛔ The population is stated ONCE, for exactly what it interpolates.
            # `deployment["armed"]` is the per-FILE DEPLOYMENT subset, so calling it
            # "the surface(s) that do arm it" claimed the WHOLE armed population was
            # deployment files — false whenever a non-deployment surface arms it and no
            # deployment file does, which is the arm-2 case immediately below (fresh
            # review of PR #12016, P3). The old noun also produced a tautology
            # ("deployment file(s) are themselves deployment files"), so it is gone
            # rather than reworded around.
            # ⛔ NO consequence is asserted from the assignment (fresh review of PR
            # #12016, P3): the walk's per-file verdict is "some line of this file
            # ASSIGNS the flag a truthy value", which is not "a build using this file
            # carries the flag". ⛔ `ARG TORTOISE_EMBED_GATE=1` is no longer one of the
            # divergence shapes READ ON — it is build-time only and never reaches the
            # container's environment, so `#12022` routes it to `outside_runtime`
            # (a deployed process never reads it) instead of counting it as a hit. ⛔ THE
            # `ENV …=1` / `ENV …=0` SHAPE IS NO LONGER ONE OF THEM EITHER: last-wins makes
            # the walk read the file OFF, and an arm
            # (`test_the_LAST_assignment_in_a_file_decides_its_arming`) pinned it until the
            # #14544 B-arm cut deleted that arm with the file's B cases (review F2) — an earlier
            # revision of this comment still claimed it read ON, the "a sentence wider
            # than the measurement under it" class this probe exists to police (fresh
            # review of PR #12474, P3, measured). The one remaining shape is
            # a builder-stage-only `ENV` in a multi-stage build, since nothing here reads
            # stage semantics — ⛔ AND ITS DIRECTION IS A FALSE ARM, not an under-report:
            # the reader takes a NON-FINAL stage's `ENV` as the file's value, so the file
            # reads ON while the image ships without it (`#12978`, measured with
            # `docker build`/`docker run`; `DECLARED_CHANNEL_BOUNDS` carries it as
            # `reads_wrong`, never as `cannot_see`). Stated as examples, never as an enumeration — a list here
            # is what `#12070` item 1 recorded rotting. The claim
            # is deleted rather than qualified — a second arm here would be another
            # sentence to falsify, and the per-FILE caveat below already carries the
            # meaning.
            armed_clause = (
                f"the flag is armed in deployment file(s) "
                f"({', '.join(armed_deployment_files)}) — this reading is per FILE and "
                "does not model that merge"
            )
        elif shipped["armed"]:
            # ⛔ NOT "a TEMPLATE": this arm is reached by ANY armed non-deployment
            # surface, and `config/` and `.github/workflows` are IN that population —
            # a template-only noun would name a population narrower than the arm's, so
            # the consequence is stated for whatever actually armed. (Stated as a shape
            # on purpose: on this tree BOTH of those read OFF, so asserting they arm it
            # would be a measurement the walk did not make — the very defect class this
            # PR removes; fresh review of PR #12016, P3.)
            armed_clause = (
                f"the surface(s) that do arm it ({', '.join(shipped['armed'])}) do "
                "not deploy the container's environment on their own, so no armed "
                "non-deployment surface makes this a shipped default (the `#11455` "
                "reading)"
            )
        elif shipped["unmeasured"]:
            # ⛔ "nothing arms it" over an UNREAD path is the exact doctrine
            # `flag_in_shipped_configs` forbids: a file that could not be read is not
            # a file that is silent. This arm exists because the absence claim below
            # would otherwise be published over a path the walk never read (fresh
            # review of PR #12016, P3).
            armed_clause = (
                "no surface the walk could READ arms it, but "
                f"{', '.join(shipped['unmeasured'])} could not be read — so "
                "'nothing arms it' is UNMEASURED here, not a measurement"
            )
        else:
            armed_clause = (
                "no shipped surface arms it at all, so there is no armed surface "
                "for a deployment to inherit"
            )
        # ⛔ The per-FILE fact is stated FIRST and no deployment consequence is
        # asserted then retracted (fresh review of PR #12016 P3, #12070 item 4): a
        # reader quoting the leading clause of the old wording carried the false
        # statement even though the parenthetical retracted it.
        # ⛔ The leading clause names the population THIS READING measured (`#12549`
        # defect 1's cause-split, applied to the NOT-ARMED half). It used to name
        # `deployment["silent"]` ALONE — hardcoded from the state before `#12549`, where
        # `on is False` implied a non-empty `silent`. The fix adds `DISAGREE`, which is
        # in NEITHER `silent` nor `armed`, so that clause rendered
        # `silent deployment file(s): [] declare no gate of their own — read from that
        # file ALONE the deployment is unarmed` on a tree whose services disagree: a
        # VACUOUS cause, and a consequence claim about a population of zero. Worse, the
        # ARMED sibling was named NOWHERE in this note, because `armed_clause` takes its
        # DISAGREE arm FIRST (measured on
        # `{'docker-compose.yml': 'DISAGREE', 'Dockerfile.hosted': 'ON'}` — `armed`
        # non-empty, `silent` empty, and no clause named the arm) (`#12902` fresh
        # review, P1). A published diagnostic must name ITS OWN measured state, which is
        # the same rule `#12070` item 4 states for the leading clause.
        not_armed: list[str] = []
        if deployment["silent"]:
            not_armed.append(
                f"silent deployment file(s) {deployment['silent']} declare no gate of "
                "their own — read from that file ALONE the deployment is unarmed")
        if deployment["armed"] and deployment["disagreeing"]:
            # Only when `armed_clause` will speak about the DISAGREEMENT instead of the
            # arm — otherwise that clause names `armed` itself and this would repeat it.
            not_armed.append(
                f"deployment file(s) {deployment['armed']} DO arm it — the hold is the "
                "per-service disagreement, never an absence of arms")
        if not not_armed:
            # Reached on a pure-DISAGREE tree. Non-vacuous, and it does not assert a
            # population of zero as if it were a measurement.
            not_armed.append(
                "no deployment file ends silent; the hold is the state named below")
        notes.append(
            "shipped default NOT armed for every deployment file (hold this row "
            f"at PARTIAL — {'; '.join(not_armed)}; "
            f"{per_file_scope_note(deployment)}; {armed_clause})"
        )
    if not stated or not shared or not gated:
        verdict = "NOT MET"
    elif (not on_by_default or undeclared or unparsed or duplicates
          or stale or bypass_declarations or violations or register_error):
        # EITHER condition alone means the rule is not the write path's
        # operative rule: the flag is the operator's, and a writer the gate
        # never sees is a path the rule never reaches.
        # ⛔ `#11444`: an OUTSIDE-GATE writer no longer holds the row BY ITSELF.
        # Reading (b) — recorded on `#11085` — accepts a writer that is *"a named,
        # accepted exception in the product"*, and `tortoise.session_indexer::main`
        # is exactly that (declared there, owner `#5008`). It holds whenever the
        # product does NOT name it (`undeclared`), which is the same falsifier with
        # the decision applied.
        # ⛔ And this is the honest limit, not a gap to be closed here: naming a LIVE
        # undeclared writer (as `exempt`, or as `recognised_producer` when its body
        # really does route) DOES green the row — that naming IS the acceptance
        # reading (b) asks for. What a register edit CANNOT do is green it with a
        # name that has no writer behind it (`stale`). Everything else that can be
        # wrong with a name lands in `violations` and holds too: an inadmissible class
        # (`bypass`), no owning issue, a `reason` that does not cite the writer, or a
        # route the body does not make.
        verdict = "PARTIAL"
    else:
        verdict = "MET"
    return Row(
        bullet=1,
        text=BULLETS[0],
        verdict=verdict,
        command="uv run python tools/dod_5090_probe.py --json",
        observed="; ".join(notes),
        notes=notes,
    )


# ── Bullet 2 — "no vector is stored without a path to query it" ─────────────
#: ── Row 2 reads the SAME product register row 1 reads (`#11492`) ─────────────
#: `#11444` taught row 1 to read `tortoise/embed_writer_register.py` and `#11492` left row 2
#: untouched: the same nineteen writers were judged two ways in one file — row 1 said *"every
#: writer routes or is a named exception"*, row 2 said *"unresolved writers: [19 names]"* — because
#: row 2 built its hold from the `unknown` set and never read the declaration. One population, two
#: readings, and the one that holds the epic shut was the one that knew least.
#:
#: ⛔ **Row 2 asks a DIFFERENT question, so the fix is not "reuse row 1's class".** Row 2 asks
#: *"is every stored vector on a label the query leg can serve?"*, and the fact it needs is WHICH
#: LABEL each writer stores to — which no class expresses. `#11492` required the reading to be
#: decided rather than assumed, and it is **Case B**: the register classified but carried no label
#: (`WriterClass` was `{cls, reason, owner_issue}`). Measured at `810eb838c5`, the label is also not
#: DERIVABLE per writer: the `MERGE|CREATE (:Label` literal in a writer's OWN body yields one label
#: for THREE of the twenty, two conflicting labels for two (`_event_plain_merge` `{Event, Source}`,
#: `_rebuild_all_replay` `{Batch, Session}` — and `Batch`/`Session` are NOT served, so a
#: derivation that "picks one" either misses an unserved label or invents a false `NOT MET`; an
#: argument against the DERIVATION, not a claim that either writer is held — both are
#: `unresolved_write`, so `written_labels` flattens their label to the unresolved sentinel before
#: the hold set is computed and their DECLARATION is the reading this row scores), and no usable
#: label for the other fifteen. ⚠️ Those fifteen fail for SEVERAL reasons — do not name one as
#: "the" reason: a label in a `MATCH` the derivation does not credit because a `MATCH` is a read
#: (`_embedding_repair_attempt`'s own `MATCH (e:Event {eventId:$eid})`), a store clause held in a
#: module constant (`_write_capture_turns` executing `_TURN_WRITE_CYPHER`), a property-map merge over
#: a constant tuple (`_update_entity`'s `_CANONICAL_ENTITY_ID_PROPS`), a store delegated to another
#: writer (`_index_process_unit` → `_session_event_write`), a writer that only BUILDS a clause
#: (`set_embedding_clause`), and one whose statement is its caller's
#: (`_event_raw_write_door`). ⛔ Those six are a SAMPLE, NOT the set — the other NINE fail for none
#: of them: a carrier whose value a later pass stores (`add_point`, `_journal_event_raw_write`), a
#: writer whose body issues no store at all — a read, a read into a dict, comment PROSE
#: (`_compare_views`, `_graph_fingerprint`, `turn_prior_vectors`, `_index_gate_read`, `_apply_one`),
#: or a docstring QUOTING one (`_prewipe_synthetic_write_scope`, whose whole body is a `return`; the
#: `SET n.embedding = NULL` it quotes is `_rebuild_all_replay`'s, and that writer is NOT among these
#: fifteen), and a label interpolated at runtime
#: (`restore_graph`'s `(n:{safe_labels})`) — which is why `NO_LIVE_VECTOR` / `LABELS_AT_RUNTIME`
#: exist. The two-label pair is NOT among them: `_event_plain_merge` and
#: `_rebuild_all_replay` keep their `MERGE`s in their own bodies, which is why their own Cypher
#: NAMES two.
#:
#: So the register now DECLARES it (`WriterClass.stores`: a label tuple, or `NO_LIVE_VECTOR` /
#: `LABELS_AT_RUNTIME`) and this row reads that declaration. Same shape as `#11444`, not a second
#: one: **policy as declared data, read by the instrument** — the field's settled pattern (OPA,
#: *Philosophy*: policy is decoupled from the service *"so that the people responsible for policy
#: can read, write, analyze, version, distribute, and in general manage policy separate from the
#: service itself"*), and the same one-owner rule that keeps `route_calls()` from holding a second
#: spelling of the register's own seam list. The vocabulary itself is read from the register
#: (:func:`stores_dispositions`), never re-spelled here.
#:
#: ⛔ What is NOT weakened (the issue's falsifiers, each pinned in
#: `tests/test_dod_5090_probe.py`):
#:   * a writer whose vector lands on a label `run_vector_query` does not serve still holds the
#:     row — a declared label outside `served_labels()` lands in `stored-without-a-query-path` and
#:     the row reads `NOT MET`, so that set can become non-empty again;
#:   * a writer NOTHING declares still holds the row as `unresolved writers` — an undeclared writer
#:     is a hole, never a silent pass (`#11492`'s own falsifier);
#:   * a `bypass` in the declaration holds the row. ⛔ `#11492` found that a bypass was only NOTED
#:     before — `real_bypasses` never reached the verdict — so the note and the hold are now the
#:     same condition;
#:   * a `duplicate` identity and an unparseable module are DIFFERENT defects and are not resolved
#:     by any declaration (a collided writer's label was overwritten, so no label is knowable).
#: ⚠️ The residual, stated rather than implied: a `NO_LIVE_VECTOR` or label-tuple declaration is
#: accepted BY NAME once it is shaped as one (`_store_reading`). The instrument cannot re-derive
#: "this writer stores no live vector" — that is `UNDECIDABLE_WRITE_SHAPES`, data flow — so a false
#: `NO_LIVE_VECTOR` for a writer that DOES store is indistinguishable here from a correct one.
#: That is row 1's `exempt` residual one row over, and its mitigation is both halves re-derived at
#: HEAD by `tests/test_embed_writer_register_contract.py` —
#: `::test_every_declared_label_names_a_store_and_no_stored_label_is_undeclared` for every declared
#: label (both directions) and `::test_a_no_live_vector_declaration_executes_no_store_clause` for
#: every `NO_LIVE_VECTOR` entry. ⛔ `#14948` (wave 2) deleted the census suite that held these, so
#: for one wave NEITHER half was re-derived; the `#15805` review restored them at one grain, with
#: the blind spots enumerated in those tests' own docstrings — read there, not here, because a
#: list restated here re-stales the moment one of them is closed. Beyond those the mitigation is
#: still "the register is product code under review" — which is what #15806 tracks.
#: ⛔ State the residual at its true size (round-1 review): the `NO_LIVE_VECTOR` scan proves the
#: writer's own body executes no store clause, which is NOT the same as proving it stores nothing —
#: a door that EXECUTES A CALLER-SUPPLIED statement (`sdk::_event_raw_write_door`) cannot be pinned
#: from its own body at all. `#11641` gave that door a BOUND instead of a body-shaped pin — it owns
#: `sdk::_RAW_WRITE_DOOR_LABELS`, REFUSES a statement outside its DECLARED GRAMMAR (`MATCH` /
#: `MERGE` / `CREATE` / `SET` / `REMOVE` / `FOREACH` — every construct on its refusal list, `WITH` /
#: `UNION` / `CALL` / `CALL { … }` / `OPTIONAL MATCH` / `LOAD CSV` / `IN TRANSACTIONS`, is refused
#: in CLAUSE position by `tortoise.vector_write::statement_uses_unmodelled_scope`), REFUSES a
#: statement naming any label outside that set (or one it renders by INTERPOLATION, which no bound can
#: read off the text), and — since the write-target reader landed — REFUSES a statement whose WRITE
#: TARGET alias is unbound, unlabelled, outside the set, or whose labels it mutates. ⛔ That
#: claim used to be held by a `LABEL_EVIDENCE` needle in `tests/test_embed_writer_register.py`,
#: deleted with that census suite by `#14948` (wave 2); it is re-derived again at one grain by
#: `tests/test_embed_writer_register_contract.py::test_every_declared_label_names_a_store_and_
#: no_stored_label_is_undeclared` (restored by the `#15805` review), which reads the declaration
#: against the writer's own body rather than against a hand-written needle. ⚠️ The bound
#: narrows that half; it does not close it: review still catches WHICH label the door's own
#: declaration names, and the bound only catches what the writer's statement TEXT proves. ⛔ THE
#: RESIDUAL, VERBATIM, because an earlier revision of this paragraph claimed totality and was
#: measured FALSE: the bound refuses the DECLARED construct list (`WITH`, `UNION`, `CALL` including
#: `CALL { … }`, `OPTIONAL MATCH`, `LOAD CSV`, `IN TRANSACTIONS`) and a `FOREACH` whose loop variable
#: re-binds an alias a node pattern already binds; the list is a DECLARATION, not a proof of
#: exhaustiveness — a scope construct it does not name is not refused. Clause text a helper builds is
#: read as text like any other, so a construct inside it is refused too. Every half of this is named
#: in the door's own docstring rather than left implied. (The mutating-procedure shape that earlier
#: revisions named here is no longer outside the bound: a procedure is a `CALL`, and `CALL` is
#: refused.)
ROW2_REGISTER_MODULE = REGISTER_MODULE


def stores_dispositions() -> dict[str, str]:
    """The two NON-label dispositions, read from the register that DEFINES them.

    ⛔ Not literals held here. `NO_LIVE_VECTOR` / `LABELS_AT_RUNTIME` are the register's own
    vocabulary, and a copy in this file would drift in the FALSE-HOLD direction: a renamed
    disposition would leave every correct `no-live-vector` declaration reading as an unusable one,
    holding a row on a correct tree. Same reasoning as :func:`route_calls`, one vocabulary over.
    """
    from tortoise import embed_writer_register as register

    return {"no_vector": register.NO_LIVE_VECTOR,
            "at_runtime": register.LABELS_AT_RUNTIME}


def _store_reading(
    entry: object, dispositions: dict[str, str]
) -> tuple[tuple[str, ...] | str | None, str | None]:
    """How to READ one declaration's ``stores`` — ``(reading, violation)``.

    ⛔ No `writer` parameter, on purpose: every violation string below is written WITHOUT a key,
    and both call sites prefix the writer when they record it. Passing the writer in made it read
    as though this function attributed the message, while it never did (a dead parameter — measured
    by AST, `#11492`'s review), and the next editor interpolating it would silently change the
    malformed-`stores` note text.

    ``reading`` is a label tuple, a disposition string, or ``None`` for "nothing usable", and
    ``violation`` is the NAMED reason (empty when the declaration is shaped as a declaration).

    ⛔ Every unusable shape is a VIOLATION, never an unresolved label: an empty tuple, a LIST (a
    frozen declaration must not be editable in place by a consumer — `register.load()` refuses one
    for the same reason), a bare string outside the vocabulary, a non-string member — each is a
    declaration that tried to answer row 2's question and did not, and reading any of them as
    "stores nothing" is exactly the silent pass the falsifier forbids. `#11492` grades a TAMPERED
    or INJECTED register too, so this checks the shape itself rather than inheriting
    `register.load()`'s invariant.
    """
    if isinstance(entry, str):
        if entry in (dispositions["no_vector"], dispositions["at_runtime"]):
            return entry, None
        return None, (
            f"declares stores={entry!r}, which is neither a label tuple nor one of "
            f"{sorted(dispositions.values())}"
        )
    if not isinstance(entry, tuple):
        return None, (
            f"carries no usable `stores` declaration ({type(entry).__name__}) — row 2 cannot say "
            "which label its vector lands on, and that is a hole in the DECLARATION"
        )
    if not entry:
        return None, (
            "declares an EMPTY stores tuple — a shrug is not an answer; say "
            f"{dispositions['no_vector']!r} if the writer stores no live vector"
        )
    bad = [label for label in entry if not isinstance(label, str) or not label]
    if bad:
        return None, f"declares stores={entry!r} with non-label members {bad!r}"
    # A Cypher label's SHAPE, re-checked here rather than inherited from `register.load()` (the
    # same discipline `_OWNER_ISSUE_RE` follows for `owner_issue`). Without it a tampered
    # `("Ev ent",)` would be compared as a label and land outside the served set — a `NOT MET` on
    # a declaration no reader could call valid, i.e. a false hold.
    shapeless = [label for label in entry if not _STORE_LABEL.fullmatch(label)]
    if shapeless:
        return None, f"declares stores={entry!r} with {shapeless!r}, which are not Cypher labels"
    return tuple(entry), None


def resolved_stored_labels(written: dict[str, str] | None = None,
                           writers: dict[str, dict] | None = None) -> dict:
    """Row 2's register read: resolve the writers whose own Cypher named NO label (#11492).

    ``written`` is :func:`written_labels`' derivation — the MEASUREMENT, which always wins where it
    succeeded. This only fills the gaps it left, and only for the population a declaration is owed
    for (`unresolved_write` ∪ `ungated`, the same tuple row 1 scores). ⛔ `duplicate` is NOT in that
    population: a collided identity's label was overwritten by the later definition, so no
    declaration can know it, and resolving one would erase a defect the row reports.

    Returns a dict of buckets, so the caller reports rather than summarises:

    * ``labels`` — ``{writer: (label, …)}`` resolved from the declaration (all compared to served);
    * ``no_vector`` — declared `NO_LIVE_VECTOR` (named; contributes no label);
    * ``at_runtime`` — declared `LABELS_AT_RUNTIME` (HOLDS: no served-set comparison is possible);
    * ``undeclared`` — nothing declares it (HOLDS: the issue's own falsifier);
    * ``violations`` — ``{writer: why}`` a declaration that does not answer the question (HOLDS);
    * ``classes`` — ``{writer: cls}`` for every DECLARED writer, so a `bypass` is read from the
      declaration as well as from the census (row 2 holds on either);
    * ``error`` — the register could not be read (HOLDS as UNMEASURED; every bucket the
      DECLARATION feeds is empty, because an unreadable declaration resolves nothing and blames
      nobody) — but ``partial`` is deliberately NOT one of them: it is measured from the CENSUS,
      before the register is touched, so it survives the failure boundary. ⛔ Keep it there: moving
      that computation inside the `try` (to make this sentence literally true) would delete the
      `MORE THAN ONE label` evidence on the error path, which is the "a `PARTIAL` that names
      nobody" defect the row's own comments and its pin exist to prevent.

    Plus ``error``: a register that cannot be read yields NO resolution at all and a NAMED error,
    never an empty declaration (which would render every writer `undeclared` and blame the product
    for the instrument's failure).
    """
    writers = embedding_writers() if writers is None else writers
    written = written_labels(writers) if written is None else written
    out: dict = {"labels": {}, "no_vector": [], "at_runtime": [], "undeclared": [],
                 "violations": {}, "classes": {}, "partial": [], "contradictions": [],
                 "error": None}
    # ⛔ A PARTIAL measurement is NOT an unresolved one. `UNKNOWN(two labels: Event, Batch)` is the
    # derivation REPORTING TWO LABELS it did measure — one of which may be unserved — so a
    # declaration must never replace it: narrowing it to `("Event",)` (or erasing it with
    # `NO_LIVE_VECTOR`) drops the measured label before the served-set comparison and reads `MET`
    # (`#11492`'s review, reproduced by injection on an `ungated` writer). These HOLD the row and
    # are named; no declaration resolves them.
    out["partial"] = [
        writer for writer, label in sorted(written.items())
        if label.startswith(PARTIAL_LABEL_PREFIX)
    ]
    candidates = [
        writer for writer, label in sorted(written.items())
        if label.startswith("UNKNOWN") and writer not in out["partial"]
        and writers.get(writer, {}).get("kind") in ("unresolved_write", "ungated")
    ]
    try:
        declared = _normalise_declared_keys(declared_writers())
        dispositions = stores_dispositions()
    except Exception as exc:  # noqa: BLE001, RUF100 — fail-closed, and NAMED
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    # Every declared CLASS, unfiltered by population: a `bypass` anywhere in the declaration is a
    # defect this row HOLDS on (`#11492` — before it, a bypass only produced a note), and reading it
    # here rather than from the census alone means a bypass declared for a writer whose label
    # derives fine is still named.
    out["classes"] = {w: str(entry.get("cls") or "") for w, entry in declared.items()}
    for writer in candidates:
        if writer not in declared:
            out["undeclared"].append(writer)
            continue
        reading, violation = _store_reading(declared[writer].get("stores"), dispositions)
        if violation:
            out["violations"][writer] = violation
        elif reading == dispositions["no_vector"]:
            out["no_vector"].append(writer)
        elif reading == dispositions["at_runtime"]:
            out["at_runtime"].append(writer)
        else:
            out["labels"][writer] = reading
    # ⛔ A declaration is read for EVERY declared writer, not only for the ones whose derivation
    # failed. Where the derivation SUCCEEDED, a declaration that disagrees with the measured label
    # is a CONTRADICTION — never overwrite the measurement, and never drop the claim either: the
    # contradiction itself is the finding. `#11492`'s last review measured the false pass this
    # closes: a live-register writer declared `stores=("Event", "Batch")` (a shape
    # `register.load()` accepts) was skipped as "derivation already won", so `Batch` never reached
    # the served-set comparison and the row could read `MET` over a declared unserved label.
    # Neither side is assumed right — part of the derivation is a heuristic (module-label stem, a
    # documented override) — so the row reports both sides instead of picking a winner.
    for writer, entry in sorted(declared.items()):
        if writer in candidates or writer in out["violations"]:
            continue
        measured = {label.strip() for label in written.get(writer, "").split(",") if label.strip()}
        if not measured or written.get(writer, "").startswith("UNKNOWN"):
            continue  # no concrete label on this row's side to disagree with
        reading, violation = _store_reading(entry.get("stores"), dispositions)
        if violation:
            # ⛔ The FOURTH shape, and the same drop as the `at_runtime` arm above: an unusable
            # declaration returns `(None, violation)`, and discarding the violation left `None`
            # neither a disposition nor a tuple, so it fell straight through with no contradiction
            # recorded. `('Point', 'Batch', 3)` then read `MET` — a declaration naming a second,
            # unserved label, dropped before the served-set comparison because one member was
            # malformed. This row grades a TAMPERED or INJECTED register too (`_store_reading`'s own
            # docstring says so), so `register.load()`'s refusal is not available as a defence here.
            out["violations"][writer] = violation
        elif reading == dispositions["no_vector"]:
            out["contradictions"].append(
                f"{writer}: declares {dispositions['no_vector']!r} but its own Cypher measures "
                f"{sorted(measured)}")
        elif reading == dispositions["at_runtime"]:
            # ⛔ The THIRD arm, and the one this check first shipped without: `LABELS_AT_RUNTIME` is a
            # `str`, so it satisfied neither arm above and the declaration was silently DROPPED — a
            # contradiction accepted as agreement, and the row free to read `MET`. It contradicts a
            # MEASURED label exactly as the other two do: the derivation resolved `Point`, while the
            # declaration says the label is not statically knowable. Latent only while both live
            # `at_runtime` writers are candidates whose derivation failed; one writer edit away from
            # a false `MET` in the epic's published evidence (review finding, P1).
            out["contradictions"].append(
                f"{writer}: declares {dispositions['at_runtime']!r} but its own Cypher measures "
                f"{sorted(measured)}")
        elif isinstance(reading, tuple) and not set(reading) <= measured:
            out["contradictions"].append(
                f"{writer}: declares {sorted(reading)} but its own Cypher measures "
                f"{sorted(measured)}")
    return out


def written_labels(writers: dict[str, dict] | None = None) -> dict[str, str]:
    """``{writer: label}`` for every write path that STORES a vector.

    Includes the ungated session writers (they store an `:Event` vector) and
    excludes `producer`s: a function that computes a vector another function
    writes is not a label of its own. A label is `UNKNOWN` only when neither
    the writer's own Cypher nor its module's Cypher resolves it — and that is
    reported, never guessed.
    """
    writers = embedding_writers() if writers is None else writers
    # `unresolved_write` is INCLUDED and mapped to UNKNOWN: a function that
    # writes an embedding without a recognised producer call is a write path
    # whose label this instrument could not resolve, so it must hold the row —
    # excluding it made the row claim `written ⊆ served` over a set that left
    # out the very paths its sibling row flags (this tool's own review, P1).
    # `duplicate` is INCLUDED for the same reason: the later definition
    # overwrote the earlier one's label, so that label is UNRESOLVED — leaving
    # it out made bullet 2 read `MET` while bullet 1 held `PARTIAL` on the same
    # hole (this tool's own review, P2).
    return {
        w: (d["label"] if d["kind"] in ("gated", "ungated")
            else ("UNKNOWN(unresolved producer)" if d["kind"] == "unresolved_write"
                  else DUPLICATE_LABEL))
        for w, d in sorted(writers.items())
        if d["kind"] in ("gated", "ungated", "unresolved_write", "duplicate")
    }


def unparsed_modules(writers: dict[str, dict] | None = None) -> list[str]:
    """Modules whose writers could not be enumerated — a hole, never a zero.

    Returns the repo-relative PATHS: one sentinel key for every unparseable
    module named a hole with no location (this tool's own review, P3).
    """
    writers = embedding_writers() if writers is None else writers
    return sorted(d["at"] for d in writers.values() if d["kind"] == "unparsed")


#: `#11747` — a width is irrelevant here: the statement is BUILT, never executed,
#: so the probe plants a two-element vector rather than importing the encoder.
_CACHE_PROJECTION_PROBE_VECTOR: tuple[float, ...] = (0.5, 0.25)


def _statement_stores_vector(stmt, vector_props) -> bool:
    """Would this statement STORE one of ``vector_props``? — the one predicate.

    ⛔ The two doors put the vector in DIFFERENT places, and a probe that read only
    one would be blind to the other (`#12015` review, finding 1):

    * a NODE statement LIFTS each vector into its own top-level param, because it
      needs a per-property store clause (`n.embedding = vecf32($embedding)`) for
      the width narrowing — so the name appears in ``stmt.params``;
    * a RELATION statement passes the whole bag as ONE param (``SET r += $props``),
      so the name appears in ``stmt.params["props"]`` and NOWHERE else.

    Reading only ``stmt.params`` against a relation statement answers "no vector"
    on a tree where the vector IS stored — a FALSE PASS in the instrument, the
    same class of blindness this derivation exists to remove. So both shapes are
    read, and neither is assumed: the predicate asks the statement what it would
    write, wherever that statement puts it.
    """
    params = getattr(stmt, "params", None) or {}
    bags = [params]
    inner = params.get("props")
    if isinstance(inner, dict):
        bags.append(inner)
    return any(prop in bag for bag in bags for prop in vector_props)


def _relationship_target(rel_type: str) -> str:
    """`<relationship:TYPE>` — the ONE owner's spelling, read lazily (`#12015`).

    Imported inside the call so this module keeps importing without a graph or a
    projection available; `cache_projection.relationship_target` is the single place
    the format is decided (the plan's report keys, the operator line and this row's
    orphan set all read it).
    """
    from tortoise.cache_projection import relationship_target

    return relationship_target(rel_type)


def cache_projection_store_labels() -> dict:
    """The labels `cache_projection` can still put a vector on — MEASURED, not read.

    ⛔ `#11747`: `cache_projection.node_statement` was storing a vector on
    `:Session` while this row read `MET` with `stored-without-a-query-path: none`.
    The reason is the DISCOVERY's blind spot, not a gap in the served set: the
    writer emits `f", n.{prop} = {form}"` (a property name INTERPOLATED into the
    clause), which is one of the shapes `_EMBED_WRITE` and the AST pass cannot
    decide — so the writer was absent from `embedding_writers()` entirely and its
    label never reached the served-set comparison. (`tortoise/embed_writer_register`
    says the same in its own words; `INVISIBLE_SHAPES["interpolated_property"]`
    pins it.)

    So this derivation does not read the writer's SOURCE — it RUNS the writer's
    own pipeline (`node_from_row` → `node_statement`) for every label in
    :data:`tortoise.cache_projection.NODE_TABLES` and asks the resulting
    statement what it would actually store. That is immune to the spelling of
    the clause by construction: the answer is read off ``stmt.params``, where a
    vector appears only when a store clause was emitted for it.

    ⛔ BOTH RECORD DOORS ARE PROBED, and neither is assumed: a vector reaches this
    writer through the record's ``embedding`` COLUMN (point/event/source/… carry
    one) or through the row's open-set ``props`` TAIL — which is the ONLY door on
    `public.session`, whose `chk_session_props_no_derived` refuses nothing at all
    (`NOT (props ?| ARRAY[]::text[])`). A shape that REFUSES the name is a
    measurement of that door, not a hole; a label where NO door could be
    built is reported as unmeasured, which holds the row rather than answering
    for it.

    ⛔ THE PLANTED PROPERTY NAME IS DERIVED, never the literal `"embedding"`
    (`#11747` review, finding 3). Both doors are planted with
    :func:`tortoise.cache_projection.stored_vector_props` — the seam designed to be
    widened — so the day a second vector property joins it, this probe plants
    that one too. A literal here would leave an unserved store of the new
    property in NO ``stmt.params`` the probe inspects, and row 2 would keep
    printing `stored-without-a-query-path: none` — the same "second copy of the
    set" this change removes on the served side.

    ⛔ THE WHOLE PER-LABEL DERIVATION IS INSIDE THE FAIL-CLOSED ENVELOPE
    (`#11747` review, finding 4). It used to wrap only the imports and the two
    door-builds, so a label in `cp.NODE_TABLES` that
    `cp.KEY_PROPERTY` does not know made this function RAISE `KeyError` — taking
    the whole DoD report down instead of holding row 2 at `PARTIAL`, which is what
    this function's own contract says an unbuildable shape does. A `KeyError` here
    is a MEASUREMENT FAILURE, and it is recorded as one.

    ⛔ THREE DOORS, not two (`#11747` review, finding 5). The two RECORD doors
    above both enter through :func:`~tortoise.cache_projection.node_from_row`, and
    `record_plan` is public: a caller may hand it a `RecordNode` it built itself,
    which never passes the row→property map. That path is guarded ONLY by
    :func:`~tortoise.cache_projection.node_statement`'s own check, so it is
    probed as its own door — otherwise this row's claim (*"every label a write
    path embeds is one the query path serves"*) would be measurably narrower than
    stated, and deleting that one check would leave the row `MET`.

    ⛔ A RELATIONSHIP IS THE SAME QUESTION WITH NO LABEL AT ALL (`#12015`). The
    record's `public.relation` rows carry a property bag too, and the writer emits
    `SET r += $props` — so an `embedding` key lands a vector on an EDGE, where
    `run_vector_query` (node-only) can never reach it. Node labels alone therefore
    left this half of row 2 unmeasured: the row kept printing
    `stored-without-a-query-path: none` over an edge vector, exactly the blindness
    `#11747` closed for `:Session`. So every RELATIONSHIP TYPE the writer can be
    handed (`tortoise.security.KNOWN_REL_TYPES`) is probed through the two doors
    that exist for edges — the record row (`relation_from_row`) and a
    directly-built `RecordRelation`, since `record_plan` is public — and the types
    that would store one are returned as ``relationships``.

    ⚠️ A relationship type is NOT a label and has no place in the served-label
    comparison: it is reported in its OWN key, and row 2 unions
    ``<relationship:TYPE>`` into the orphan set, where nothing in the served
    vocabulary can ever match it — which is the correct answer (there is no edge
    query path) rather than a comparison that is true by construction.

    Returns ``{"labels": frozenset[str], "relationships": frozenset[str],
    "relationships_probed": frozenset[str], "unmeasured": {target: why},
    "error": str|None}`` — ``relationships_probed`` is the edge population the arm
    PLANTED ON and saw a door refuse, so an empty ``relationships`` cannot be confused
    with an unrun arm — ``error`` means the
    projection could not be imported at all, so nothing was measured and the row
    must not read as if something had been.
    """
    try:
        from tortoise import cache_projection as cp
        from tortoise import record_projection as rp
    except Exception as e:  # an unimportable projection is UNMEASURED
        return {"labels": frozenset(), "relationships": frozenset(),
                "relationships_probed": frozenset(),
                "unmeasured": {}, "error": f"{type(e).__name__}: {e}"}
    stored: set[str] = set()
    edge_stored: set[str] = set()
    #: The predicates this arm PLANTED ON and saw a door REFUSE — appended where the door
    #: RECORDED A DROP of the planted vector, never derived from the input list NOR from
    #: "a statement was built" (both were measured wrong: a door over an empty bag builds
    #: a statement too — `#12015` review, finding C).
    edge_probed: set[str] = set()
    unmeasured: dict[str, str] = {}
    for label in sorted(cp.NODE_TABLES):
        try:
            # The record's own key column for this label (the schema's contract key).
            key_column = rp.snake(cp.KEY_PROPERTY[label])
            key = f"dod-5090-probe-{rp.snake(label)}"
            # DERIVED, not the literal: whatever this projection stores, planted.
            vector_props = sorted(cp.stored_vector_props())
        except Exception as e:
            unmeasured[label] = f"{type(e).__name__}: {e}"
            continue
        vector = list(_CACHE_PROJECTION_PROBE_VECTOR)
        planted = {prop: vector for prop in vector_props}
        # (1) the `props` TAIL — the open set every table carries. (2) the record's
        # `embedding` COLUMN, where the table has one. Both through `node_from_row`.
        record_rows = (
            ("props tail", {key_column: key, "props": dict(planted)}),
            ("embedding column", {key_column: key, **planted}),
        )
        statements: list[tuple[str, object]] = []
        errors: list[str] = []
        for door, row in record_rows:
            try:
                statements.append((door, cp.node_statement(cp.node_from_row(label, row))))
            except Exception as e:  # a refusal is one door's answer
                errors.append(f"{door}: {type(e).__name__}: {e}")
        # (3) the DIRECT writer door — `node_from_row` is out of the path entirely.
        try:
            statements.append((
                "direct writer",
                cp.node_statement(cp.RecordNode(
                    label=label, key=key,
                    props={key_column: key, **planted}))))
        except Exception as e:
            errors.append(f"direct writer: {type(e).__name__}: {e}")
        if not statements:
            # NOTHING could be built: hold the row rather than answering for it.
            unmeasured[label] = "; ".join(errors)
            continue
        for _door, stmt in statements:
            if _statement_stores_vector(stmt, vector_props):
                stored.add(label)
                break
    # ── the EDGE doors (`#12015`) ─────────────────────────────────────────────
    # Every allowlisted predicate: the answer is per-TYPE, so a rule that exempted
    # one type would be invisible to a probe that planted on a single favourite.
    # Both edge doors are built, and a type whose doors could not be built at all is
    # UNMEASURED rather than assumed clean.
    try:
        from tortoise.security import KNOWN_REL_TYPES
        edge_types = sorted(KNOWN_REL_TYPES)
        vector_props = sorted(cp.stored_vector_props())
    except Exception as e:
        unmeasured[_relationship_target("ANY")] = f"{type(e).__name__}: {e}"
        edge_types = []
    for rel_type in edge_types:
        vector = list(_CACHE_PROJECTION_PROBE_VECTOR)
        planted = {prop: vector for prop in vector_props}
        key = f"dod-5090-probe-{rel_type}"
        row = {"rel_type": rel_type, "src_label": "Point", "src_key": key,
               "tgt_label": "Point", "tgt_key": key, "idx": 0,
               "props": dict(planted)}
        edge_statements: list[tuple[str, object]] = []
        edge_errors: list[str] = []
        try:
            edge_statements.append(
                ("record row", cp.relation_statement(cp.relation_from_row(row))))
        except Exception as e:  # a refusal is one door's answer
            edge_errors.append(f"record row: {type(e).__name__}: {e}")
        try:
            edge_statements.append((
                "direct edge",
                cp.relation_statement(cp.RecordRelation(
                    rel_type=rel_type, src_label="Point", src_key=key,
                    tgt_label="Point", tgt_key=key, idx=0,
                    props=dict(planted)))))
        except Exception as e:
            edge_errors.append(f"direct edge: {type(e).__name__}: {e}")
        if not edge_statements:
            unmeasured[cp.relationship_target(rel_type)] = "; ".join(edge_errors)
            continue
        for _door, stmt in edge_statements:
            if _statement_stores_vector(stmt, vector_props):
                edge_stored.add(rel_type)
            # ⛔ A type counts as PROBED only when the planted vector REACHED a door and
            # the door RECORDED refusing it (`#12015` review, finding C — MEASURED: a
            # population derived from `edge_types` stayed full when the plant was
            # disabled, and so did one derived from "a statement was built", because a
            # door over an empty bag builds a statement too. The arm's own observation is
            # the only signal that it planted something and saw the rule work).
            if any(prop in getattr(stmt, "dropped_vectors", {})
                   for prop in vector_props):
                edge_probed.add(rel_type)
    return {"labels": frozenset(stored),
            "relationships": frozenset(edge_stored),
            # ⛔ The POPULATION the edge arm actually PLANTED ON and saw refused
            # (`#12015` review). Without it, "no relationship stores a vector" and "no
            # relationship was ever probed" are the same answer — the empty set — and
            # deleting the whole edge block leaves the door's own test green. It is
            # recorded only where a door RECORDED A DROP of the planted vector, so an arm
            # that stops planting cannot still report full coverage.
            "relationships_probed": frozenset(edge_probed),
            "unmeasured": unmeasured, "error": None}


def served_labels() -> set[str]:
    """The labels `run_vector_query` can query — its declared vocabulary.

    Deliberately NOT the same source as `written_labels`: the written side comes
    from the Cypher literals, the served side from the query vocabulary, so the
    two can disagree — which is the bullet.
    """
    from tortoise.security import VALID_ENTITY_TYPES, entity_label

    # ⛔ The labels the RUNNER actually serves — `run_vector_query` validates
    # against `VALID_ENTITY_TYPES` and then labels the query via `entity_label`.
    # `ENTITY_TYPE_LABELS.values()` is a SECOND, independently maintained
    # declaration: a type added to one and not the other would make this row
    # claim a query path that does not exist (or miss one that does).
    return {entity_label(t) for t in VALID_ENTITY_TYPES}


def scored_labels(
    written: dict[str, str] | None = None, writers: dict[str, dict] | None = None
) -> dict:
    """The map **row 2 SCORES**: the derivation, with the register's declarations filled in.

    Returns ``{"labels", "by_writer", "unresolved", "resolution"}``. ⛔ This is the ONE place the two inputs are combined,
    and it exists because combining them in two places is how a row and its own pin disagree:
    `written_labels()` is the pure MEASUREMENT (it never reads the register) and stays that way, so a
    caller that wants what the row scored — the row itself, or a test pinning the row's implication —
    must come through here. `#11492`'s review caught the first draft claiming in a comment that
    resolving in place made `written_labels()`' own callers see the resolved map; it could not, and a
    pin built on that belief would have reddened the next lane on a CORRECT tree.

    Rules, in one place:

    * a label the DERIVATION resolved wins, always — the register is a supplement, never a
      replacement (`#11444`);
    * a writer whose derivation failed and whose declaration names labels contributes those labels;
    * a writer declared `NO_LIVE_VECTOR` contributes NO label (it has no store of its own);
    * a writer declared `LABELS_AT_RUNTIME` stays unresolved, named by its own disposition;
    * a writer nothing declares, or one whose declaration does not answer, stays unresolved;
    * a `duplicate` identity stays unresolved regardless of any declaration — its label was
      overwritten, which no declaration can repair;
    * ⛔ **a declaration that CONTRADICTS a measured label HOLDS the row** (not "is ignored"). The
      derivation is still never overwritten, but a declared label the writer's own Cypher does not
      name is a disagreement between the product and the measurement — and silently discarding it
      was a FALSE PASS `#11492`'s last review measured: a live-register writer declared
      `stores=("Event", "Batch")` (a shape `register.load()` accepts) was dropped because its
      derivation had succeeded, so `Batch` never reached the served-set comparison and the row could
      read `MET` over a declared unserved label. Neither side is assumed right — the derivation is a
      heuristic in part (module-label stem, a documented override), the declaration is product
      judgement — so the row reports the contradiction instead of picking a winner.
    """
    writers = embedding_writers() if writers is None else writers
    written = written_labels(writers) if written is None else dict(written)
    resolved = resolved_stored_labels(written, writers)
    # The SERVED-SET comparison's subject: every label a write path stores a vector on. A
    # multi-label declaration contributes EACH label, never a joined string — `#11492`'s first
    # draft joined them into one value, which then failed the comparison as a "label" named
    # `Point, Subject, Object, Source, Event` and read `NOT MET` on a correct tree.
    labels: set[str] = {label for label in written.values() if not label.startswith("UNKNOWN")}
    for declared_labels in resolved["labels"].values():
        labels.update(declared_labels)
    for writer in resolved["no_vector"]:
        # A `no-live-vector` declaration contributes NO label — that is what makes
        # `stored-without-a-query-path` a statement about STORES rather than about names.
        written.pop(writer, None)
    # `unresolved` is row 2's HOLD set: every writer whose label is still not a label after the
    # declaration was read. A writer the register resolved is NOT in it (that is the whole fix).
    unresolved = {fn: label for fn, label in written.items() if label.startswith("UNKNOWN")}
    for writer, declared_labels in resolved["labels"].items():
        unresolved.pop(writer, None)
        written[writer] = ", ".join(declared_labels)
    for writer in resolved["at_runtime"]:
        # Kept OUT of `written`'s resolved set and named by its own disposition: the value is not a
        # label, so it must never reach the served-set comparison as one.
        written.pop(writer, None)
        unresolved[writer] = AT_RUNTIME_LABEL
    return {"labels": labels, "by_writer": written, "unresolved": unresolved,
            "resolution": resolved}


def score_path_bullet() -> Row:
    """Bullet 2 — every label a write path embeds is one the query path serves."""
    writers = embedding_writers()
    # ── #11492: the map this row SCORES — the derivation with the product register's declared
    # labels filled in, through the ONE combinator (:func:`scored_labels`). ⛔ The DERIVED label
    # still wins wherever it exists: the register is a SUPPLEMENT to the measurement, never a
    # replacement (`#11444`'s third verification checkbox, one row over).
    scored = scored_labels(writers=writers)
    written, labels, unknown, resolved = (
        scored["by_writer"], scored["labels"], scored["unresolved"], scored["resolution"])
    # ⛔ `#11747`: the cache projection is a WRITE PATH this row could not see. Its store
    # clause interpolates the property name (`f", n.{prop} = {form}"`), which is one of the
    # shapes `_EMBED_WRITE`/`_writes_an_embedding` cannot decide — so it was ABSENT from
    # `embedding_writers()` and a `:Session` vector reached the graph with this row reading
    # `MET`. `cache_projection_store_labels()` measures it by running the writer instead of
    # reading it, and its labels join the SAME served-set comparison as the derived ones:
    # `Session` is not in `served`, so its presence in `projection["labels"]` makes `orphans`
    # non-empty and this row `NOT MET` — the falsifier for a re-introduced write.
    # ⚠️ `projection["labels"]`, NOT the `labels` map above (`#11747` review, finding 5):
    # `labels` is the writer DERIVATION's map and never contains `Session`, so a reader
    # tracing where `Session` enters this comparison would be sent to a map it is not in.
    projection = cache_projection_store_labels()
    served = served_labels()
    # ⛔ `unknown` is row 2's OWN hold set, and it is computed AFTER resolution: a writer the
    # register resolved is no longer unknown (that is the whole fix), while a writer declared
    # `labels-at-runtime` still is — the declaration answered WHERE the vector lands with "it
    # depends", which cannot be compared to the served set. The at-runtime writers are ALSO
    # named by their own note below, so they are held once and reported twice, never counted as
    # `unresolved writers` (a different, sharper defect: nothing declares them at all).
    # ⛔ An UNREADABLE register means NOTHING was resolved, so every outside-gate writer is
    # "unresolved" only in the sense that the instrument could not ask — and naming them as
    # `unresolved writers` ("nothing in the product says which label they store on") would blame
    # the PRODUCT for the instrument's own failure in the same cell that says it does not.
    # `#11492`'s round-2 review measured exactly that contradiction on the live population; the
    # UNMEASURED note is the whole of what an unreadable register can say.
    unresolved_undeclared = [] if resolved["error"] else sorted(
        fn for fn in unknown if writers[fn]["kind"] in ("unresolved_write", "ungated")
        and fn not in resolved["at_runtime"] and fn not in resolved["violations"]
        and fn not in resolved["partial"]
    )
    duplicates = sorted(w for w, d in writers.items() if d["kind"] == "duplicate")
    unparsed = unparsed_modules(writers)
    # A writer whose label is unresolved and which NO note above accounts for: a `gated` writer
    # whose own Cypher named NO single label (label `UNKNOWN`, one label — NOT the
    # `UNKNOWN(two labels: …)` shape, which is a MEASUREMENT: it is subtracted via
    # `resolved["partial"]` and named by its own "MORE THAN ONE label" note), or a `duplicate`
    # (reported by its own note below). `#11492`'s review caught the first draft narrowing the
    # `unresolved writers` note to the declaration population and thereby dropping the `gated` case
    # from the evidence while still holding the row — a `PARTIAL` naming nobody.
    #
    # ⛔ Subtracted BY KIND, never emptied on `resolved["error"]` (round-2 review, P2): the two
    # note populations have DIFFERENT subjects. `unresolved_undeclared` is about writers only the
    # register could have declared, so an unreadable register makes it unknowable and it is emptied
    # above. A `gated` writer's label came from its OWN Cypher and the register was never consulted
    # for it — its declaration is unaffected by whether the register could be read, so emptying this
    # set would re-create the very defect the comment above records: a `PARTIAL` that names nobody.
    # The expression is equivalent to the previous one whenever the register IS readable.
    unexplained = sorted(
        set(unknown) - set(resolved["at_runtime"])
        - set(resolved["violations"]) - set(duplicates) - set(resolved["partial"])
        - {fn for fn in unknown
           if writers[fn]["kind"] in ("unresolved_write", "ungated")}
    )
    # ⛔ `#11747`: the PROJECTION's labels are compared against the served set in the same
    # comparison, but they are deliberately NOT folded into `labels` — that map is this row's
    # writer DERIVATION, and its note is pinned as such (a fixture-built writer tree asserts its
    # own exact content). Keeping the two populations separate in the notes and united only in
    # the comparison is what lets the row catch an unserved projection label WITHOUT the
    # instrument's writer tree appearing to gain a writer it does not have.
    # ⛔ `#12015`: a RELATIONSHIP type that would store a vector is an orphan BY
    # CONSTRUCTION — no edge query path exists for it to be served by — so it joins
    # the ONE orphan set as `<relationship:TYPE>` and can never match `served`. It is
    # unioned here rather than compared on its own so the row keeps a single answer:
    # a second comparison would be a second place for the verdict to disagree with
    # the line that prints it.
    edge_orphans = {_relationship_target(rel_type)
                    for rel_type in (projection.get("relationships") or ())}
    orphans = (labels | set(projection["labels"]) | edge_orphans) - served
    notes = [
        f"written labels: {sorted(labels)}",
        # The evidence for the comparison below: HOW the cache projection's labels were obtained.
        # Named on every run — `#11492` learned that a `MET` resting on a declaration is
        # invisible unless the row prints where each label came from, and this one rests on a
        # MEASUREMENT the discovery cannot make at all (`#11747`).
        "cache projection vector targets (MEASURED by running "
        "cache_projection.node_from_row → node_statement over every record label — the "
        "`embedding` column, the `props` tail, and a directly-built `RecordNode` — "
        f"#11747): {sorted(projection['labels'])}",
        # `#12015`: the same measurement over EDGES, under its OWN key — a relationship
        # type is not a label and must not be read as one. Named on every run for the
        # same reason the line above is: a `MET` must not rest on an unprinted set.
        "cache projection RELATIONSHIP vector targets (MEASURED by running "
        "cache_projection.relation_from_row → relation_statement over every allowlisted "
        "predicate — the `props` bag and a directly-built `RecordRelation` — "
        f"#12015): {sorted(projection['relationships'])}",
        # The POPULATION the edge arm actually planted on and saw a door refuse. Without this
        # line an empty `relationships` is the SAME PRINTED EVIDENCE as an arm that never ran:
        # both read `stored-without-a-query-path: none` / `MET` (`#12015` review, finding D —
        # `relationships_probed` was computed and never read, so the row could not tell the two
        # apart). The neighbouring note states the rule: a `MET` must not rest on an unprinted set.
        "cache projection RELATIONSHIP door PLANTED ON and saw REFUSE (an empty population "
        "holds this row at PARTIAL — it is NOT evidence that no edge stores a vector): "
        f"{sorted(projection['relationships_probed'])}",
        f"served labels (run_vector_query vocabulary): {sorted(served)}",
        f"stored-without-a-query-path: {sorted(orphans) or 'none'}",
    ]
    if projection["error"]:
        notes.append(
            "cache projection vector targets: UNMEASURED "
            f"({projection['error']}) — the projection could not be imported, so NOTHING is "
            "claimed about where it stores (hold this row at PARTIAL)"
        )
    if projection["unmeasured"]:
        notes.append(
            "cache projection targets whose store could not be MEASURED (hold this row at "
            "PARTIAL — no door could be built for it). A record label, or a "
            "`<relationship:TYPE>` for an EDGE, which is NOT a label: "
            + "; ".join(f"{target}: {why}" for target, why in
                        sorted(projection["unmeasured"].items()))
        )
    if resolved["error"]:
        notes.append(
            "#11492 — labels resolved from the product register "
            f"({ROW2_REGISTER_MODULE}): UNMEASURED ({resolved['error']}) — the register could "
            "not be read, so NO writer is resolved and none is blamed on the product"
        )
    elif (resolved["labels"] or resolved["no_vector"] or resolved["at_runtime"]
          or resolved["undeclared"] or resolved["violations"]):
        # The histogram row 1 prints over its own population, one row over: a reader must be able
        # to see that a `MET` here rests on DECLARED labels rather than derived ones.
        notes.append(
            "#11492 — labels resolved from the product register "
            f"({ROW2_REGISTER_MODULE}): {len(resolved['labels'])} label-resolved · "
            f"{len(resolved['no_vector'])} declared no-live-vector · "
            f"{len(resolved['at_runtime'])} labels-at-runtime · "
            f"{len(resolved['undeclared'])} undeclared · "
            f"{len(resolved['violations'])} malformed"
            + ("; " + ", ".join(
                f"{w}={', '.join(v)}" for w, v in sorted(resolved['labels'].items()))
               if resolved["labels"] else "")
            + ("; " + ", ".join(resolved["no_vector"])
               if resolved["no_vector"] else "")
        )
    if resolved["at_runtime"]:
        notes.append(
            "writers whose stored label is decided at RUNTIME (hold this row at PARTIAL — the "
            "declaration cannot name a label, so no served-set comparison is possible): "
            f"{resolved['at_runtime']}"
        )
    if resolved["violations"]:
        notes.append(
            "malformed stores declarations (hold this row at PARTIAL — a declaration that did "
            "not answer WHERE the vector lands): "
            + ", ".join(f"{w}: {why}" for w, why in sorted(resolved["violations"].items()))
        )
    # ⛔ `#11492` round-2/round-3 review. The two note populations have DIFFERENT subjects and are
    # gated DIFFERENTLY, one layer up — do not "restore" them to a shared rule:
    #   * `unresolved_undeclared` is about writers only the REGISTER could have declared, which is
    #     unknowable when the register cannot be read → it is EMPTIED on `resolved["error"]`, so an
    #     unreadable register cannot print "nothing in the product says which label they store on"
    #     in the same cell that says it blames nobody. The blame belongs to the instrument.
    #   * `unexplained` is about a writer whose label came from its OWN Cypher and named NO single
    #     label (`gated`, label `UNKNOWN`) — the register was never consulted for it, so an
    #     unreadable register does not excuse dropping it → it is subtracted BY KIND, never emptied,
    #     or the row holds `PARTIAL` while naming nobody (the defect round 1 fixed). ⛔ The
    #     `UNKNOWN(two labels: …)` shape is NOT here: it is a MEASUREMENT, removed by
    #     `- set(resolved["partial"])` and named by its own "MORE THAN ONE label" note — deleting
    #     that note as "redundant" would re-create a `PARTIAL` naming nobody, one branch over.
    if unresolved_undeclared:
        notes.append(
            "unresolved writers (hold this row at PARTIAL — nothing in the product says which "
            f"label they store on): {unresolved_undeclared}"
        )
    if resolved["contradictions"]:
        notes.append(
            "declarations that CONTRADICT the writer's own Cypher (hold this row at PARTIAL — the "
            "declaration is not ignored and the measurement is not overwritten; the disagreement "
            f"is the finding): {'; '.join(resolved['contradictions'])}"
        )
    if resolved["partial"]:
        notes.append(
            "writers whose own Cypher names MORE THAN ONE label (hold this row at PARTIAL — a "
            "PARTIAL measurement is not a gap, so no declaration may narrow it): "
            f"{resolved['partial']}"
        )
    if unexplained:
        notes.append(
            "writers whose label is unresolved and which this row does not resolve from a "
            f"declaration (hold this row at PARTIAL): {unexplained}"
        )
    if duplicates:
        notes.append(
            "duplicate writer identities (hold this row at PARTIAL — the later "
            f"definition overwrote the earlier one's label): {duplicates}"
        )
    if unparsed:
        notes.append(f"unparseable modules (hold this row at PARTIAL): {unparsed}")
    # ── #10541: the census turns "cannot resolve" into a SCORED answer ───────
    # A function the vocabulary could not resolve is only a hole in the
    # measurement if NOTHING says which of the three honest classes it is in.
    # Once it carries one, the row has a RECORDED ANSWER for every unresolved
    # writer — which is the whole of #10541. It is NOT a licence to move the
    # verdict: the writer set is unchanged and `unknown` still holds the row at
    # PARTIAL below, because re-classing a writer does not make the vocabulary
    # resolve it. (An earlier draft read this as "a complete measurement" and
    # flipped the row to MET, breaking bullet 2's own falsifier; reverted.)
    # ⛔ The census population is the `unresolved_write` set — the SAME set
    # `test_every_unresolved_writer_carries_a_census_class` walked. That arm was cut with
    # the #14544 B cases (review F2), so the set-equality below is stated and not graded: a
    # writer classed here but absent from `WRITER_CENSUS` reds no test. It is NOT
    # `unknown`, which also carries the `duplicate` identities. A duplicate is
    # a DIFFERENT defect (two definitions collided, so the later one's label
    # overwrote the earlier one) and has no key it could EVER have in
    # `WRITER_CENSUS`, so iterating `unknown` printed a census over a
    # population of ZERO whenever a duplicate was the only unresolved entry,
    # and reported a collision as "#10541's own defect". This row is quoted
    # into #5090's body as evidence, so the misattribution is what a reader
    # sees (review at `adde2763f`, blocking).
    # ⛔ `#11492` narrowed this population: it is the writers row 2 could STILL not resolve —
    # `unresolved_write` AND still in `unknown` — because once the product declares a label the
    # writer's label IS resolved, and the census's job (give a scored answer for a writer whose
    # label the vocabulary could not resolve) is discharged by the declaration instead. The
    # `kind` gate is kept for the reason below: a `duplicate` identity is a DIFFERENT defect with
    # no key it could ever have in `WRITER_CENSUS`, so it is never a census subject even when its
    # label is unresolved.
    unresolved_writers = {fn: d for fn, d in writers.items()
                          if d["kind"] == "unresolved_write" and fn in unknown}
    # ⛔ `real_bypasses` is computed over EVERY writer, never over `unresolved_writers`: a
    # register declaration resolves a writer OUT of `unknown`, and deriving the bypass hold from
    # that population would mean the better the declaration, the fewer defects the row can see —
    # a census `bypass` on a declared writer would read `MET` and appear in no note (`#11492`'s
    # round-2 review, both reviewers, verified by injection). The census class is a property of the
    # WRITER; whether this row managed to resolve its label is not.
    # `unknown` is STILL wider than this population by three label-keyed groups, and none is a
    # census SUBJECT — but one of them is a census MEMBER, which is why the header says `N of M`
    # and the segments reconcile instead of pretending they are the same set:
    #   * `duplicate` identities — a collided name has no census key, ever;
    #   * `gated`/`ungated` writers whose label derivation failed — their ROUTE is resolved, which
    #     is what `kind` records, so the three #10541 route classes cannot apply to them;
    #   * a writer declared `labels-at-runtime` — unresolved by DECLARATION rather than by a gap.
    #     ⛔ It IS counted here when its `kind` is `unresolved_write` (both of `#11492`'s runtime
    #     writers are), and its census class is the one that applies. An earlier wording of this
    #     comment claimed the opposite; the note is the artifact, so it names what it counts.
    # An out-of-vocabulary class (a typo'd or retired entry) is NOT a class: it
    # would otherwise fall through BOTH `by_class` (gated on CENSUS_CLASSES) and a
    # `unclassified` gated only on `is None` — the shape this code had before the
    # `not in CENSUS_CLASSES` gate below — leaving the writer named nowhere and
    # every class total reading 0 over a non-empty population. The sibling
    # falsifier catches the typo in CI; the instrument must not lie meanwhile.
    unclassified = sorted(fn for fn in unresolved_writers
                          if _census_class(fn) not in CENSUS_CLASSES)
    by_class: dict[str, list[str]] = {}
    for fn in unresolved_writers:
        cls = _census_class(fn)
        if cls in CENSUS_CLASSES:
            by_class.setdefault(cls, []).append(fn)
    if unresolved_writers:
        notes.append(
            # ⛔ THE HEADER NAMES THE PROPERTY, NEVER ONE LABEL (`#11495`'s review, measured).
            # `unresolved_writers` is `kind == "unresolved_write" and fn in unknown`, and
            # `scored_labels()` puts a writer declared `labels-at-runtime` into `unknown` with
            # `AT_RUNTIME_LABEL` — so a census SUBJECT can carry `UNKNOWN(unresolved producer)`
            # OR `UNKNOWN(labels decided at runtime)`. The header used to say the former, and on
            # the LIVE tree BOTH of its two subjects carried the latter, i.e. the note
            # contradicted the runtime note four cells to its left inside one published row.
            # "whose label is STILL UNKNOWN" is exactly the predicate the population is built
            # from, so no segment on the line can falsify it.
            "#10541 census over the writers whose label is STILL UNKNOWN (neither "
            f"the derivation nor a declaration resolved it) — {len(unresolved_writers)} of "
            f"{len(unknown)} UNKNOWN-labelled writers: "
            # A middle dot, not `" | "`: `Row.observed` joins these notes into
            # ONE markdown table cell, and a pipe there used to split a
            # 4-column row into seven. `_table` now escapes the character at
            # the EMITTER (`_cell`), so this is legibility, not the guard —
            # which is the point: a per-note rule is only as wide as the last
            # author to remember it.
            + " · ".join(
                # ⛔ The `unclassified=` segment is what makes the totals RECONCILE
                # to the `N` in the header. An out-of-vocabulary class is in no
                # `by_class` bucket, so without this the line could read
                # "1 of 1 … recognised_producer=0 · exempt=0 · bypass=0" — a
                # header claiming one writer and three totals summing to zero,
                # which is the same "silently omits a writer" defect this note
                # was re-worded to stop. `by_class` covers in-vocabulary classes
                # and `unclassified` covers the rest, so the segments now sum to
                # `len(unresolved_writers)` by construction.
                [
                    f"{cls}={len(by_class.get(cls, []))}"
                    + (f" ({', '.join(sorted(by_class[cls]))})"
                       if by_class.get(cls) else "")
                    for cls in CENSUS_CLASSES
                ]
                + ([
                    f"unclassified={len(unclassified)}"
                    f" ({', '.join(unclassified)})"
                ] if unclassified else [])
            )
        )
    if unclassified:
        notes.append(
            f"UNCLASSIFIED writers (hold this row at PARTIAL — #10541's own "
            f"defect): {unclassified}"
        )
    real_bypasses = sorted(
        fn for fn in writers if _census_class(fn) == CENSUS_BYPASS
    )
    if real_bypasses:
        notes.append(
            f"REAL BYPASSES (#10541 class 3 — a defect, not an exemption): "
            f"{real_bypasses}"
        )
    overridden = sorted(_overridden_writers() & set(written))
    if overridden:
        notes.append(
            f"labels assigned by the DOCUMENTED override, not derived from "
            f"Cypher (reported, as that comment promises): {overridden}"
        )
    # ⛔ #10541: the census CLASSIFIES the unresolved set; it does not license
    # moving this verdict. `test_an_unresolved_writer_is_reported_and_holds_
    # bullet_two_at_partial` is bullet 2's own falsifier and it encodes the
    # honesty rule: while a writer is unresolved the row cannot claim a
    # COMPLETE measurement. Re-classing the writer does not make the vocabulary
    # resolve it, so the row keeps holding. The open fork is recorded on
    # #10541 — flipping this is a decision, not a cleanup.
    # ⛔ #11492: what DOES move it, and what still cannot.
    #   * a writer RESOLVED from the product register (`resolved['labels']` / `no_vector`)
    #     is no longer in `unknown`, so the hold it used to create is gone — that is
    #     reading (b) applied to THIS row's question, not row 1's class reused: the
    #     declaration states a LABEL, and the label is compared to the served set here.
    #   * a declared label OUTSIDE the served set is `orphans`, i.e. `NOT MET` — the
    #     falsifier's whole point (`stored-without-a-query-path` can go non-empty again).
    #   * `at_runtime`, a malformed declaration, and an UNREADABLE register all HOLD: the
    #     first cannot be compared to the served set at all, and the last two are holes in
    #     the declaration rather than answers. A `MET` over a register nobody could read is
    #     the UNMEASURED-is-not-nothing misattribution row 1 refuses, one row over.
    #   * a `bypass` in the declaration HOLDS — `#11492` found it was only NOTED before
    #     (`real_bypasses` never reached the verdict), so the note and the hold are now one
    #     condition. It is read from the DECLARATION as well as the census: the register is
    #     where a class is declared, and `CENSUS_BYPASS` is the instrument's own vocabulary.
    register_bypasses = sorted(
        writer for writer in writers
        if str((resolved.get("classes") or {}).get(writer, "")) == CENSUS_BYPASS
    )
    if register_bypasses:
        notes.append(
            "REAL BYPASSES (hold this row at PARTIAL — a bypass is a DEFECT, never an "
            f"exemption): {register_bypasses}"
        )
    verdict = "NOT MET" if orphans else (
        "PARTIAL" if (unknown or unparsed or duplicates or real_bypasses or register_bypasses
                      or resolved["partial"] or resolved["contradictions"]
                      or resolved["at_runtime"] or resolved["violations"]
                      or resolved["error"]
                      or projection["error"] or projection["unmeasured"]
                      # An EMPTY edge population is not a clean edge population: no door
                      # refused anything, so nothing was measured on the edge axis.
                      or not projection["relationships_probed"])
        else "MET")
    return Row(
        bullet=2,
        text=BULLETS[1],
        verdict=verdict,
        command="uv run python tools/dod_5090_probe.py --json",
        observed="; ".join(notes),
        notes=notes,
    )


# ── Bullet 3 — "a fallback query reports the fallback" ─────────────────────


class _Catalogue:
    """A scripted graph: returns a different (rows, exc) per call, in order.

    Deterministic, embedded, no LLM, no corpus — the smallest case that can
    distinguish the three mechanisms `run_vector_query` can take.
    """

    def __init__(self, responses: list[tuple[list, BaseException | None]]) -> None:
        self._responses = list(responses)
        self._i = 0

    def query(self, cypher, params=None, timeout=None):
        if self._i >= len(self._responses):
            rows, exc = [], None
        else:
            rows, exc = self._responses[self._i]
            self._i += 1
        if exc is not None:
            raise exc
        return type("_R", (), {"result_set": rows or []})()


VEC = [0.1] * 384


def fallback_probe(degraded: dict | None = None) -> dict[str, str]:
    """Force each of the three vector mechanisms and read the caller's trace.

    Returns ``{mechanism: verdict-from-the-trace}`` where each value is the
    trace entry's own ``mechanism`` (or a readable failure). Bullet 3 is MET
    only when a caller can tell a full scan from an indexed read WITHOUT
    reading `search_engine.py` — which is `#4999`'s contract.

    ``degraded``, when passed, is FILLED with the same three probes' `#2952`
    reading (``{mechanism: {"degraded", "reason", "declared"}}``). It is an
    out-parameter rather than a second return value so every existing caller
    keeps the mechanisms dict it already reads.
    """
    # The breakers are module state: snapshot and restore them, because a
    # "read-only" instrument must not un-trip the vector breaker in whatever
    # process imports it (this tool's own review, P2 — `measure()` already does
    # this for the gate flags). ⛔ NOT `deepcopy`: `_CircuitBreaker` holds a
    # `threading.Lock` (`search_engine.py:167`), so a deepcopy raises
    # `TypeError: cannot pickle '_thread.lock' object` — measured, and it fired
    # the moment a real search had registered a breaker, which is exactly the
    # state this restore exists to protect. The SLOT values are primitives.
    import tortoise.search_engine as _se
    from tortoise.search_engine import (
        VECTOR_MECHANISM_KEY,
        declared_degraded_read,
        reset_circuit_breakers,
        run_vector_query,
    )

    _SLOTS = ("fail_threshold", "cooldown_seconds", "_fails", "_open_until", "_probing")

    def _snapshot() -> dict[str, dict]:
        return {
            name: {slot: getattr(b, slot) for slot in _SLOTS if hasattr(b, slot)}
            for name, b in (getattr(_se, "_BREAKERS", {}) or {}).items()
        }

    snapshot = _snapshot()

    def _restore() -> None:
        breakers = getattr(_se, "_BREAKERS", None)
        if not isinstance(breakers, dict):
            return
        for name, state in snapshot.items():
            b = breakers.get(name)
            if b is None:
                continue
            for slot, value in state.items():
                # A slot we cannot restore is reported by the state it leaves,
                # not fatal to a measurement.
                with contextlib.suppress(Exception):
                    setattr(b, slot, value)
        # Every breaker this probe CREATED is absent from `snapshot`, so the loop
        # above cannot reach it — and in a FRESH process the snapshot is `{}`,
        # which is the CLI's state, `measure()`'s state, and the state this
        # tool's first test starts from. `_probe_mechanisms` lazily registers the
        # vector breaker (`_breaker_record` → `search_engine._breaker`), so that
        # entry stayed behind in the CALLER's process: measured at `37fa883bd`,
        # `before {}` → `after {'vector': (0, 0.0, False)}` (review P3). The
        # previous restore could not see it because its falsifier PRE-CREATED the
        # breaker — the one state in which the snapshot is not empty. Reset first,
        # so a thread already holding the object keeps a CLOSED, clean breaker,
        # then un-register it: a read-only instrument must leave the module's map
        # the way it found it. `_BREAKERS_LOCK` is the map's own lock and is never
        # held across a query (that is `_CircuitBreaker._lock`), so this cannot
        # stall the caller; a lock we cannot take still gets the reset above.
        created = [name for name in list(breakers) if name not in snapshot]
        if not created:
            return
        for name in created:
            b = breakers.get(name)
            if b is not None:
                with contextlib.suppress(Exception):
                    b.reset()
        lock = getattr(_se, "_BREAKERS_LOCK", None)
        acquired = False
        if lock is not None:
            # A lock we cannot take (or does not exist) still gets the reset
            # above; the un-registering below is then done unlocked, which is no
            # worse than the module's own unlocked `reset_circuit_breakers()`.
            with contextlib.suppress(Exception):
                acquired = lock.acquire(timeout=5.0)
        try:
            for name in created:
                breakers.pop(name, None)
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    lock.release()

    out: dict[str, str] = {}

    def _entry(trace):
        return next((e for e in trace if e.get("leg") == "vector"), {})

    try:
        return _probe_mechanisms(out, _entry, run_vector_query,
                                 VECTOR_MECHANISM_KEY, reset_circuit_breakers,
                                 declared_degraded_read, degraded)
    finally:
        _restore()


def _probe_mechanisms(out, _entry, run_vector_query, VECTOR_MECHANISM_KEY,
                      reset_circuit_breakers,
                      declared_degraded_read=None,
                      degraded_out: dict | None = None) -> dict[str, str]:
    def _note_degraded(name: str, trace) -> None:
        """`#2952`'s meaning, MEASURED — not asserted in prose in an epic body.

        `#4999` reports the mechanism ADDITIVELY and deliberately leaves
        `degraded` alone (`search_engine.py`: per `#2952` it means "the vector
        leg contributed no semantic results", and a brute-force scan DOES
        return semantic rows — flipping it "would make
        `require_hybrid_read` refuse a valid semantic read"). `#5090` row 3
        cited that as HALF of its evidence cell while the row's own command
        read only the mechanism key, so that half was unscored — the exact
        defect `#10465` exists to remove (review round 13, P3).
        """
        if degraded_out is None:
            return
        entry = _entry(trace)
        degraded_out[name] = {
            "degraded": entry.get("degraded"),
            "reason": entry.get("reason"),
            # The marker `#2952`'s consumer derives from the trace: `None`
            # means "this read is not declared degraded".
            "declared": (declared_degraded_read(trace)
                         if declared_degraded_read else "UNMEASURED"),
        }

    reset_circuit_breakers()
    # ⛔ The fake ROWS are `(id, score)` PAIRS, and that is load-bearing: the
    # brute-force scan reads `row[1]` as its score, so a one-element row raises
    # `IndexError: tuple index out of range` — whose message contains "index",
    # so the leg records `degraded=True, reason="index_missing"` and returns
    # `[]` while the MECHANISM key still reads `scan`. The probe then reported a
    # healthy `scan` from a read that FAILED (measured at `268512824`: `scan:
    # degraded=True reason='index_missing' count=0`). That is why `#5090` row
    # 3's `degraded` clause could never have been scored from its own command —
    # the probe never took the healthy scan branch at all (review round 13, P3).
    # (a) the index path: signature A answers with rows.
    trace: list = []
    run_vector_query(_Catalogue([([("a", 0.9), ("b", 0.8)], None)]), VEC,
                     entity_type="point", is_embedded=False, leg_trace=trace)
    out["index"] = str(_entry(trace).get(VECTOR_MECHANISM_KEY, "<key absent>"))
    _note_degraded("index", trace)

    # (b) an engine with no index API: the deliberate full scan.
    reset_circuit_breakers()
    trace = []
    run_vector_query(_Catalogue([([("a", 0.9)], None)]), VEC,
                     entity_type="point", is_embedded=True, leg_trace=trace)
    out["scan"] = str(_entry(trace).get(VECTOR_MECHANISM_KEY, "<key absent>"))
    _note_degraded("scan", trace)

    # (c) an index was EXPECTED and the query failed: the fallback that must
    #     announce itself — #4999's whole subject.
    reset_circuit_breakers()
    trace = []
    run_vector_query(
        _Catalogue([
            ([], RuntimeError("Invalid arguments for procedure")),
            ([], RuntimeError("Invalid arguments for procedure")),
            ([("a", 0.9)], None),
        ]),
        VEC, entity_type="point", is_embedded=False, leg_trace=trace,
    )
    out["scan_fallback"] = str(_entry(trace).get(VECTOR_MECHANISM_KEY, "<key absent>"))
    _note_degraded("scan_fallback", trace)
    return out


def score_fallback_bullet() -> Row:
    """Bullet 3 — the three mechanisms are distinguishable in the caller's trace."""
    degraded: dict = {}
    observed = fallback_probe(degraded=degraded)
    distinguishable = len(set(observed.values())) == len(observed)
    named = all(v.startswith("<key absent>") is False for v in observed.values())
    # ⛔ `#2952`'s meaning is HALF of what `#5090` row 3 claims ("`degraded` keeps
    # `#2952`'s meaning"), so this row's own command reads it: the mechanism is
    # reported ADDITIVELY, `degraded` stays ``False`` on all three, and no
    # `declared_degraded_read` marker is derived from the trace. A read that
    # did not happen is `UNMEASURED` (`untouched` False), never a silent pass.
    untouched = bool(degraded) and all(
        d["degraded"] is False and d["declared"] is None
        for d in degraded.values())
    notes = [f"{k}: {v}" for k, v in observed.items()]
    for k, d in degraded.items():
        marker = d["declared"]
        notes.append(
            f"{k}: degraded={d['degraded']!r} reason={d['reason']!r} "
            f"declared_degraded_read={marker if marker is not None else 'None'}")
    notes.append(f"#2952 untouched on every mechanism: {untouched} "
                 f"({len(degraded)}/{len(observed)} mechanisms read)")
    notes.append(f"distinguishable: {distinguishable}; every path reports: {named}")
    return Row(
        bullet=3,
        text=BULLETS[2],
        verdict=("MET" if distinguishable and named and untouched
                 else "NOT MET"),
        command="uv run python tools/dod_5090_probe.py --json",
        observed="; ".join(notes),
        notes=notes,
    )


# ── Bullet 4 — "V1 is decided and implemented" ─────────────────────────────

#: The phrases a DECIDED V1 would carry. Absence of all of them is the finding,
#: not a guess: V1 is `#5090`'s owner gate and only a ruling can satisfy it.
#: Case-insensitive, because a real ruling is prose ("V1: decided — Point-only,
#: 2026-11-…") and a spelling-sensitive search is a false negative with no way
#: to correct it but editing this tool (this tool's own review, P2).
V1_DECIDED_MARKERS = ("v1: decided", "v1 is decided", "v1 decided")
#: Where a ruling would land, so an undecided read says what it looked at.
V1_SURFACES = (
    "docs/architecture/STORAGE-ARCHITECTURE.md",
    "tortoise/projection/__init__.py",
)


def _plain_words(text: str) -> str:
    """The words of ``text``, with markdown and punctuation removed.

    Only for comparing a documentation line against the DoD bullet it may be
    quoting: emphasis (`**V1 is decided**`), a checklist box (`- [x] …`),
    backticks and sentence punctuation all differ between a quotation and the
    bullet it quotes, while the WORDS do not.
    """
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _restates_the_dod_bullet(line: str, bullet: str) -> bool:
    """True when ``line`` QUOTES the bullet instead of recording a ruling.

    ⛔ `V1_DECIDED_MARKERS` are matched as SUBSTRINGS, and one marker is a
    substring of the requirement it is checking: `BULLETS[3]` is `"V1 is
    decided and implemented."` and `"v1 is decided" in "v1 is decided and
    implemented."` is `True`. So any doc that **restates the bullet** — the
    single most likely edit to `V1_SURFACES`, and the editing style this PR
    uses everywhere — registered as a record that the ruling exists and flipped
    row 4 from `NOT MET` to `PARTIAL`: publishing "a V1 ruling exists" when the
    owner has not ruled. Row 4 IS the epic's owner gate, so that direction
    fabricates a decision (this tool's own review, P3).

    Containment is checked BOTH ways against the bullet's own words, because a
    wrapped quotation defeats a same-line substring test: `V1 is decided and` /
    `implemented.` on two lines raises the marker on the first, and that line is
    a PREFIX of the bullet. A line whose words are inside the bullet, or that
    contains the bullet's words, is a quotation.

    The safe direction here is a false `NOT MET`: the row is capped at `PARTIAL`
    by construction (`MET` is unreachable — a record cannot prove what shipped),
    so excluding a quotation costs nothing, while admitting one invents the
    ruling the epic stays open for.
    """
    norm_line, norm_bullet = _plain_words(line), _plain_words(bullet)
    if not norm_bullet or not norm_line:
        return False
    return norm_bullet in norm_line or norm_line in norm_bullet


def score_v1_bullet() -> Row:
    """Bullet 4 — a V1 ruling exists and the code implements it."""
    decided: list[str] = []
    quoted: list[str] = []
    open_lines: list[str] = []
    for rel in V1_SURFACES:
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not re.search(r"\bV1\b", line):
                continue
            if any(m in line.lower() for m in V1_DECIDED_MARKERS):
                # ⛔ A quotation of the bullet is NOT a record: see
                # `_restates_the_dod_bullet`. Reported, never silently dropped,
                # so the read says what it dismissed.
                if _restates_the_dod_bullet(line, BULLETS[3]):
                    quoted.append(f"{rel}:{i}: {line.strip()}")
                    continue
                decided.append(f"{rel}:{i}: {line.strip()}")
            elif re.search(r"\bOPEN\b|\bopen decision\b|human gate|owner decision",
                           line) or "never spends that decision" in line:
                open_lines.append(f"{rel}:{i}: {line.strip()}")
    notes = [
        f"decided markers found: {len(decided)}",
        "implemented: UNMEASURED(not what a decision record proves — a ruling "
        "creates the follow-up work; this row can only see the record)",
    ]
    notes += [f"restates the DoD bullet, not a ruling (excluded): {ln}"
              for ln in quoted[:3]]
    notes += [f"open: {ln}" for ln in open_lines[:3]]
    # The bullet is "decided AND implemented", and the implementation half is
    # unmeasurable here (nothing a decision RECORD contains proves what shipped),
    # so a record caps this row at PARTIAL however many decided markers it
    # carries — MET is unreachable by construction. The opposite direction is
    # equally flat: a surface that still says OPEN does NOT lower the row, so a
    # doc QUOTING the bullet cannot flip it to `NOT MET`. `open_lines` therefore
    # decides nothing about the verdict — it is carried in `notes` (review, P3:
    # the branch used to claim a distinction it did not make).
    verdict = "NOT MET" if not decided else "PARTIAL"
    return Row(
        bullet=4,
        text=BULLETS[3],
        verdict=verdict,
        command="uv run python tools/dod_5090_probe.py --json",
        observed="; ".join(notes),
        notes=notes,
    )


# ── §12.2a — the distinct-predicate count ──────────────────────────────────


#: The modules a predicate can live in without being a second RULE SET: the
#: embed seam's own module graph, walked rather than listed.
EMBED_PATH_ROOTS: tuple[str, ...] = (
    # NOT `tortoise/embeddings.py`, and for a reason about WALKING only: it is
    # the CALLER and imports half the tree, so WALKING it counted 47 unrelated
    # pattern owners as predicates. ⛔ That is NOT an argument that the seam
    # owns no predicate — see `OWNERSHIP_ONLY` immediately below, which scans
    # it for its own patterns without following its imports.
    "tortoise/embed_gate.py",
    "tortoise/value_gate.py",
)

#: Modules that can answer `NO-EMBED` but must not be WALKED.
#:
#: ⛔ `tortoise/embeddings.py` is the seam that DECIDES whether the gate is
#: consulted at all (`if embed_gate.embed_gate_enabled():`), and it is the
#: conventional home of an inline skip — so its OWN module-scope patterns are
#: predicates in exactly §12.2a's sense. It is excluded from
#: `EMBED_PATH_ROOTS` for a different reason that reads as if it covered this
#: one: its IMPORTS fan out to half the tree, which is an argument about
#: reachability, not about its own assignments. (An import makes the IMPORTER
#: depend on the IMPORTEE — Python Language Reference §5 — so no forward walk
#: from the gate can ever enter its caller; the edge runs the wrong way.)
#:
#: ⚠️ Scanned for OWNERSHIP ONLY: its imports are NOT followed.
OWNERSHIP_ONLY: tuple[str, ...] = (
    "tortoise/embeddings.py",
)


def _resolve(root: Path, parts: list[str]) -> set[str]:
    """The in-tree module file(s) a dotted import path names."""
    out: set[str] = set()
    if not parts:
        return out
    base = root / "tortoise"
    for i in range(1, len(parts) + 1):
        pkg = base.joinpath(*parts[:i])
        for cand in (pkg.with_suffix(".py"), pkg / "__init__.py"):
            if cand.exists():
                out.add(cand.relative_to(root).as_posix())
    return out


def _import_edges(root: Path, tree, path: Path) -> set[str]:
    """In-tree modules one file imports: the AST, because a regex is not.

    ⛔ Both shapes below are IN THIS TREE and both were missed by a one-line
    `from … import …` regex, each producing `count: 1 / MET` on a tree with two
    predicates (review round 3, P2):

    * `import tortoise.kind_index as ki` (a plain `import` — `kind_classifier.py:204`);
    * `from .pkg import (\n    a,\n    b,\n)` (a parenthesised, multi-line list —
      `api.py:175`, `entities.py:28`, `session_indexer.py:32`, …).
    """
    import ast

    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "tortoise":
                    targets |= _resolve(root, parts[1:])
        elif isinstance(node, ast.ImportFrom):
            spec = node.module or ""
            if node.level:  # relative: `from .` / `from ..pkg`
                # ⛔ Resolved against the IMPORTING FILE'S package, not always
                # `tortoise/`: `from .rules import _P` inside
                # `tortoise/gates/__init__.py` names `gates/rules.py`, and
                # resolving it as `tortoise/rules.py` dropped a whole subtree
                # (review round 5, P2).
                pkg_dir = path.relative_to(root).parent
                for _ in range(node.level - 1):
                    pkg_dir = pkg_dir.parent
                base = [x for x in pkg_dir.parts if x != "tortoise"]
                parts = [x for x in spec.split(".") if x]
                targets |= _resolve(root, [*base, *parts]) if parts else set()
                for alias in node.names:
                    targets |= _resolve(root, [*base, *parts, alias.name])
            elif spec == "tortoise" or spec.startswith("tortoise."):
                parts = [x for x in spec.split(".")[1:] if x]
                targets |= _resolve(root, parts)
                for alias in node.names:
                    targets |= _resolve(root, [*parts, alias.name])
    return targets


def predicate_population() -> list[str]:
    """Every module the §12.2a count SCANS: reachable-by-import PLUS owned.

    ⛔ The two halves answer two different questions and are not
    interchangeable. `embed_path_modules()` walks the gate's own import graph,
    so it can only enter a module the gate DEPENDS ON. A module that depends on
    the gate — most importantly the seam that decides whether to consult it
    (`tortoise/embeddings.py`) — owns predicates by §12.2a's definition while
    being unreachable from that walk, because an import makes the importer
    depend on the importee and never the reverse (Python Language Reference §5).
    Scanning it WITHOUT walking it is what closes that hole without dragging in
    the forty-odd unrelated pattern owners its imports reach (this tool's own
    review, P3: the count read `1 / MET` over a seam module carrying a second
    rule set).
    """
    return sorted(set(embed_path_modules()) | {
        m for m in OWNERSHIP_ONLY if (REPO_ROOT / m).exists()
    })


def embed_path_modules() -> set[str]:
    """Every `tortoise/**.py` reachable from the embed seam by LOCAL imports.

    ⛔ A two-file whitelist (this tool's own review, P1) is a search that can
    only find what it already names: a THIRD module owning its own patterns —
    the drift §12.2a forbids — measured as drift-free. This walks the import
    graph instead, so a new `embed_rules.py` imported anywhere on the embed path
    is counted the moment it exists.
    """
    return _embed_path_modules(REPO_ROOT)


@functools.lru_cache(maxsize=8)
def _embed_path_modules(root: Path) -> frozenset[str]:
    edges: dict[str, set[str]] = {}
    for path in sorted((root / "tortoise").rglob("*.py")):
        try:
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src)
        except (OSError, SyntaxError):
            continue
        mod = path.relative_to(root).as_posix()
        targets: set[str] = _import_edges(root, tree, path)
        edges[mod] = targets
    seen: set[str] = set()
    queue = [r for r in EMBED_PATH_ROOTS if (root / r).exists()]
    while queue:
        r = queue.pop()
        if r in seen:
            continue
        seen.add(r)
        queue.extend(edges.get(r, ()))
    return frozenset(seen)


def _walk_module_scope(node: ast.AST):
    """Yield every descendant of ``node`` that is NOT inside a function body.

    The population this is used for is "patterns OWNED AT IMPORT TIME": module
    statements, and class bodies (executed at import). A `re.compile` inside a
    `def`/method/lambda **body** is not owned then — it runs when it is called,
    in that call — so descending into it counts a helper's local pattern as a
    second rule set.
    """
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        yield child
        yield from _walk_module_scope(child)


def count_embed_predicates() -> dict:
    """Count the distinct predicates that can answer `NO-EMBED` (target: 1).

    A predicate is a module in `predicate_population()` that **owns identifier
    patterns** — an assignment executed at MODULE SCOPE (a `re.compile` at
    module level, or in a class body, since both run at import) — that is, the
    modules the gate imports PLUS the seam modules that decide whether the gate
    is consulted, scanned for ownership without their imports being followed.

    ⛔ A pattern compiled **inside a function body** is NOT module scope and is
    NOT counted. The docstring above said "`re.compile` at module scope" while
    the code ran `ast.walk()` over each top-level statement, which descends into
    `FunctionDef.body` — so one ordinary helper-local `pat = re.compile(...)` in
    any module of the population recorded `count: 2`, `verdict: "DRIFT"`, and
    reddened `test_the_embed_decision_has_exactly_one_predicate` (a required
    `core` leg) on a change that is not drift: asserting today's tree reds a
    required check on a CORRECT change, whose cheapest-looking repair is to
    delete the guard (this tool's own review, P3).

    Class bodies are deliberately still scanned (`_walk_module_scope` prunes
    only function/lambda bodies): a class-level pattern LIST is owned at import
    and would be a real second rule set, and a false `MET` is the failure this
    instrument exists to remove — and nothing in the population is a class
    attribute today, so this widens no live count.

    `embed_gate.embedding_verdict` is the ASK, not a predicate: it must call the
    shared one and report the shared rule id, which is checked separately
    (`RULE_SET is value_gate.RULES`).

    ⛔ A module that will not parse, or will not read, is a HOLE in the
    measurement and NOT a zero — the same doctrine the writer map states at
    `_embedding_writers`/`score_rule_bullet` ("a module that will not parse is a
    HOLE in the measurement, not a zero: its writers … are invisible to every
    row"). It used to `continue`, so an unparseable module carrying a second
    pattern list left `count: 1` and `verdict: MET` (this tool's own review,
    P3) — the verdict this whole instrument exists to withhold.
    """
    import tortoise.embed_gate as embed_gate
    import tortoise.value_gate as value_gate

    owners: list[str] = []
    unparseable: list[str] = []
    for rel in predicate_population():
        # AST, not a text pattern: an ALIASED import (`import re as _re`) is
        # still a pattern, and a substring scan missed exactly that in this
        # tool's own mutation check — the falsifier PASSED on mutated code,
        # which is the one failure a falsifier must not have.
        try:
            tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            # ⛔ Reported, never `continue`d: keyed by the PATH so the verdict
            # can name the hole it could not read.
            unparseable.append(rel)
            continue
        # ANY import-time expression that calls `.compile(` owns a pattern —
        # a single assignment AND a collection (`_PATS = [re.compile(…), …]`),
        # which is the most natural shape for "a second pattern LIST" and read
        # `count: 1 / MET` when only the single-assignment form was matched.
        # ⛔ Module scope, as the docstring says: `_walk_module_scope` prunes
        # function/lambda bodies, so a helper's LOCAL `re.compile` is not a
        # second predicate owner (review, P3).
        # ⚠️ Deliberate asymmetry, documented: an unrelated import-time
        # pattern-owning module imported by the gate also counts as an owner (a
        # false DRIFT). Over-reporting drift is the safe direction here; a false
        # `MET` is the failure this whole instrument exists to remove.
        for node in _walk_module_scope(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
                isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and c.func.attr == "compile"
                for c in ast.walk(node)
            ):
                owners.append(rel)
                break
    return {
        "count": len(owners),
        "target": 1,
        "owners": owners,
        "predicate": PREDICATE_NAME,
        "rule_ids": list(value_gate.RULES),
        "rule_set_is_shared_identity": embed_gate.RULE_SET is value_gate.RULES,
        # ⛔ `UNDETERMINED` BEFORE the two real verdicts: a population this
        # instrument could not read cannot certify `MET`, and calling it `DRIFT`
        # would claim a second rule set it never SAW. Neither answer is available
        # from a hole, so the third value is the honest one.
        "unparseable": unparseable,
        "verdict": ("UNDETERMINED" if unparseable else
                    "MET" if len(owners) == 1 and embed_gate.RULE_SET is value_gate.RULES
                    else "DRIFT"),
    }


# ── The census ─────────────────────────────────────────────────────────────


def _read(graph, cypher: str):
    """Issue a census READ through the engine's read-only verb.

    "Stores nothing" was this module's doctrine and only a convention in the
    code: `graph.query` is the write-CAPABLE verb, so the doctrine rested on
    every statement written here happening to be read-shaped (review round 15,
    P3). `GRAPH.RO_QUERY` is rejected server-side for a write, which makes the
    doctrine the engine's to enforce instead of this file's to remember.
    Measured on falkordb-server 4.20.6: `CALL db.indexes()`, `CALL db.labels()`,
    the per-label `count(n)` and the width probe answer identically through
    `ro_query`.
    """
    return graph.ro_query(cypher)


def _cypher_label(label: str) -> str:
    """``label`` as a Cypher node label, quoted by the product's OWN rule.

    ⛔ A label cannot be a query parameter, so it reaches Cypher by
    interpolation — and its value comes from the graph's own schema
    (`CALL db.labels()`, the index catalogue), i.e. from whatever a customer
    wrote there. Interpolating it raw is the shape `tortoise/graph_key_restore.py`
    already names (*"a label/property name reaches Cypher by interpolation and
    comes from the graph's own schema"*) and `tortoise/security.py` answers with
    an allowlist for the query runners. The census cannot allowlist (it reports
    labels it has never seen — that is its job), so it uses the repo's one
    identifier-quoting rule, `graph_key_restore._quote_identifier` (#7846):
    bare when bare, else backtick-quoted with interior backticks DOUBLED.
    IMPORTED, never copied — a second quoting rule would drift from the first.
    Measured on falkordb-server 4.20.6: a doubled interior backtick is REJECTED
    at parse time, so a backtick-bearing label fails closed into
    `stored=UNMEASURED(...)` rather than forming a re-purposed query.
    """
    from tortoise.graph_key_restore import _quote_identifier

    return _quote_identifier(str(label))


# ── `entity_type` ← label, and the callers that reach it (#11088) ───────────

#: The ONE SDK method the vector leg is reachable through. Named, not derived:
#: it is the function `degradation_chain` is called FROM (sdk.py's
#: `tortoise_fts_query`), and a rename there must red
#: `tests/test_dod_5090_probe.py`'s caller pin rather than silently make this
#: census name a method that no longer exists.
# ⛔ #12901 FINAL batch: the method was PRIVATISED to `_tortoise_fts_query` (body
# unchanged, public spelling a tombstone), and `tool_registry`'s rows were re-pointed
# with it — so the ONE name this census keys on moves too. A rename still reds the
# caller pin (`tests/test_dod_5090_probe.py`), which is the point of naming it.
VECTOR_LEG_SDK_METHOD = "_tortoise_fts_query"

#: The module-level runner the leg itself lives in — the second half of the
#: path, so a reader can walk it without searching.
VECTOR_LEG_RUNNER = "tortoise.search_engine.run_vector_query"

#: How many stored vectors the width probe samples. A label can hold vectors of
#: MORE THAN ONE width (an `EMBEDDING_DIM` rotation), and `stored × width` is a
#: figure only while every sampled row agrees — so the probe samples a handful
#: and REFUSES on disagreement instead of extrapolating one row across the label.
WIDTH_PROBE_SAMPLES = 5


def affected_entity_types(label: str) -> list[str]:
    """The ``entity_type`` values a vector-leg query for ``label`` answers.

    ⛔ The mapping is NOT one-to-one and that is exactly why this is not
    bookkeeping (#11088): ``security.entity_label`` sends **two** entity types
    to `:Source` (``document``, ``source``) and **two** to `:Point`
    (``point``, ``operator``). A census that names only labels therefore names
    the wrong population for the surface question it exists to answer — a
    reader would remove `:Object`'s vectors believing one query changes when it
    is one, or believe `:Source`'s vectors serve one caller when they serve two.

    Derived from :data:`tortoise.security.VALID_ENTITY_TYPES` through the
    product's ONE translation (:func:`tortoise.security.entity_label`) — never
    a second table here, so a type added to the vocabulary appears without an
    edit to this file.
    """
    from tortoise.security import VALID_ENTITY_TYPES, entity_label

    return sorted(
        et for et in VALID_ENTITY_TYPES
        if entity_label(et) == label
    )


def vector_leg_surface() -> list[dict]:
    """Every MCP tool / REST route that can hand `entity_type` to the vector leg.

    ⛔ DERIVED from :data:`tortoise.tool_registry.TOOL_REGISTRY`, the ONE
    declaration of the MCP/REST surface — never a list written here. A
    hardcoded list would be a second declaration of the surface, and the whole
    point of this half of #11088 is that the consequence is stated for *the
    tools that exist now*: a tool added tomorrow (or removed today) is named by
    this function without an edit, and one retired here cannot linger as a
    claim about a surface that no longer exists.

    The binding is `sdk_method`, not the tool NAME: `tortoise_get_point` and
    `tortoise_get_operator` are two MCP tools sharing one method, and neither a
    name match nor an `sdk_method`-only filter names both (see ⛔ below).

    `takes_entity_type` is read from the SDK method's SIGNATURE — a fact, not a
    prose sniff on a description. ⛔ It is a fact about the METHOD, not about a
    given handler: the SDK signature has `entity_type`, so this field reads
    `True` for every entry bound to it whether or not that handler forwards the
    argument. What pins a handler's FORWARDING is `named_by` — `handler forwards
    entity_type into the hybrid engine` appears only for a handler whose body
    does (review round 2, P3: the earlier wording claimed this field catches a
    stopped-forwarding handler, which it does not and cannot).

    ⛔ A `sdk_method` filter ALONE IS INCOMPLETE, and incompleteness here is a
    false claim rather than an omission: the ARCHIVED `tortoise_query`'s registry binding
    WAS `paginated_query` (its structural arm; the row is gone — the handler is frozen at
    `archive/mcp-tools/b12-last-three/tortoise_query.py`), yet it forwarded a
    `text=` argument to `tortoise_fts_query(entity_type=…)`. A census built on
    the binding would therefore name ONE tool where the surface has two. So the
    handler body is AST-scanned for a `tortoise_fts_query` call that passes
    `entity_type` — the same technique this file already uses for embedding
    writers. The TWO handler-shaped sources are unioned with a THIRD,
    :func:`_sdk_methods_on_vector_leg` (SDK methods that ask the leg for a fixed
    `entity_type`, including through a private helper), and each entry carries
    `named_by` saying which sources named it.
    """
    try:
        from tortoise.tool_registry import TOOL_REGISTRY
    except Exception as e:  # pragma: no cover - import failure is the caller's
        return [{"tools": f"UNMEASURED({type(e).__name__}: {e})"}]

    takes: object = "UNMEASURED(the SDK method could not be imported)"
    try:
        import inspect

        from tortoise.sdk import TortoiseSDK

        params = inspect.signature(
            getattr(TortoiseSDK, VECTOR_LEG_SDK_METHOD)).parameters
        takes = "entity_type" in params
    except Exception as e:
        takes = f"UNMEASURED({type(e).__name__}: {e})"

    by_binding = {t.name for t in TOOL_REGISTRY
                  if getattr(t, "sdk_method", None) == VECTOR_LEG_SDK_METHOD}
    by_handler, handler_error = _handlers_forwarding_entity_type()
    fixed_by_method, fixed_error, fixed_declared = \
        _sdk_methods_on_vector_leg()
    #: Tool name → the `entity_type` values its SDK method asks the leg for
    #: WITHOUT the caller choosing one (third source — see
    #: `_sdk_methods_on_vector_leg`).
    by_fixed = {t.name: sorted(fixed_by_method[t.sdk_method])
                for t in TOOL_REGISTRY
                if getattr(t, "sdk_method", None) in fixed_by_method}
    registered = {t.name for t in TOOL_REGISTRY}
    spec = {t.name: getattr(t, "rest_spec", None) for t in TOOL_REGISTRY}

    out: list[dict] = []
    for name in sorted(by_binding | by_handler | set(by_fixed)):
        sources: list[str] = []
        if name in by_binding:
            sources.append("registry sdk_method")
        if name in by_handler:
            sources.append("handler forwards entity_type into the hybrid engine")
        if name in by_fixed:
            sources.append("its SDK method calls the leg with a fixed entity_type")
        how = " AND ".join(sources)
        route = spec.get(name)
        if route is not None:
            rest = f"{route.method} {route.path}"
        elif name in registered:
            # ⛔ A registry tool with NO `rest_spec` is MCP-only — that is a
            # fact about the surface, not a failed measurement, and conflating
            # the two would report `tortoise_query` as unregistered.
            rest = "MCP only (no REST route)"
        else:
            rest = "UNMEASURED(handler not in TOOL_REGISTRY — not on the MCP surface)"
        fixed = by_fixed.get(name)
        entry = {
            "tool": name,
            "rest": rest,
            "named_by": how,
            "takes_entity_type": takes,
            # ⛔ Two different facts about the same tool, and collapsing them
            # would overstate one class: a PASS-THROUGH tool can ask the leg
            # for ANY type the caller supplies (`"caller-supplied"`), while a
            # fixed-type tool asks for one the caller never names. A tool that
            # is BOTH keeps both — `entity_types` reads `caller-supplied` (the
            # wider fact, so a consequence is never understated) and the fixed
            # list rides beside it as `also_fixed_entity_types` (review round 9,
            # P3: the single value silently dropped the pass-through reach of a
            # tool that also fixes a type).
            "entity_types": ("caller-supplied" if (name in by_handler or fixed is None)
                             else fixed),
        }
        if fixed is not None and name in by_handler:
            entry["also_fixed_entity_types"] = fixed
        out.append(entry)
    # ⛔ THE DERIVED-FAILURE LINE IS DECIDED FROM THE SCAN, NOT FROM `out`
    # (#11389 review, P2). The DECLARED BOUND below is appended to `out`, which
    # made `not out` UNREACHABLE whenever a declaration existed: a surface that
    # could not be derived AT ALL then published only the by-reference caveat,
    # which reads as "the scan ran and this is its known edge" — the two
    # channels separated in one direction (#11337) and silently collapsed in the
    # other. `derived_tool_rows` is the scan's own verdict, captured before
    # either caveat line is added.
    derived_tool_rows = bool(out)
    for error in (handler_error, fixed_error):
        if error:
            out.append({"tools": error})
    # ⛔ An UNRESOLVABLE `VECTOR_LEG_SDK_METHOD` empties BOTH sets, so `out` was
    # `[]` — and `takes`, which is computed to be `UNMEASURED(...)` in exactly
    # that case, had no entry to ride on. The surface then read as a MEASURED
    # "no tool can pass entity_type" beside `entity_types_whose_query_results_
    # change` naming real types: the under-reporting direction, produced by the
    # very drift the resolution pin exists to catch — a pin protects the repo,
    # not the instrument as shipped (review round 2, P2).
    if not derived_tool_rows or isinstance(takes, str):
        out.append({"tools": f"UNMEASURED(the surface could not be derived: "
                             f"{takes if isinstance(takes, str) else 'no tool resolves'})"})
    # ⛔ The DECLARED BOUND is published on its own line, never merged into the
    # scan-failure channel: it says the scan ran and this is its known edge, which a
    # reader must be able to tell apart from "the scan could not run" (#11337).
    # Emitted AFTER the derived-failure line for the same reason (#11389 review,
    # P2): the failure is the more important fact, and appending it last would
    # leave it present but unreachable when both apply.
    if fixed_declared:
        out.append({"tools": fixed_declared})
    return out


def _comprehension_targets(node: ast.AST) -> frozenset[str]:
    """The names a comprehension binds in its OWN scope.

    ⛔ A COMPREHENSION IS A SCOPE (#11389 review, P2). Its `for` target shadows
    an enclosing binding for the element, the `if` clauses and the body, so a
    `Load` of that name INSIDE the comprehension refers to the comprehension —
    not to a leg-reaching function of the enclosing method. Reading it as a
    mention published a spurious `declared bound` entry for
    `[_review_pool for _review_pool in rows]` and
    `[r for _review_pool in rows if _review_pool]`: the cry-wolf direction this
    channel exists to narrow, and invisible to the pinned fixture because its
    element is `x`. Collects TARGETS only (which may destructure, `for a, b in
    …`), never the element expression.
    """
    bound: set[str] = set()
    for gen in getattr(node, "generators", ()):
        for sub in ast.walk(gen.target):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                bound.add(sub.id)
    return frozenset(bound)


def _sdk_methods_on_vector_leg(
        ) -> tuple[dict[str, set[str]], str | None, str | None]:
    """SDK methods that call the vector leg, and the `entity_type` they ask for.

    ⛔ THE THIRD SOURCE, and the one neither of the other two can see (#11088
    review round 7, P1). A handler that never forwards `entity_type` can still
    reach the leg, because the SDK method it calls names the type itself:
    `recall_state` calls `tortoise_fts_query(…, entity_type="object")` while its
    `object_centric` default is on, and `search_sessions` calls it with
    `entity_type="event"` — so `tortoise_recall`'s DEFAULT `mode="state"` and
    `tortoise_search_sessions` both change when those labels' vectors are
    removed, and a derivation built only on forwarded arguments named neither.
    Under-reporting the surface of a surface change is the dangerous direction:
    an owner approves a change that is larger than the request describes.

    A call with **no** `entity_type=` runs the SDK's own default (`"point"`),
    which is as much of an entrant as an explicit one — the label it lands on is
    affected the same way. A non-literal argument is reported as
    `UNKNOWN(<expression>)`, never guessed into a type.

    Returns `(method name → entity types, error, declared_bound)`.

    ⛔ THE TWO REFUSAL CHANNELS ARE SEPARATE (#11337 review, P1). `error` is the
    reason the scan could not be TAKEN — a missing or unparseable source — and it
    is what makes a caller read "no SDK method reaches the leg" correctly. The
    declared bound is a DIFFERENT fact: the scan ran and its claim has a known
    edge. Overloading one slot for both made a legitimate by-reference shape red
    the real-tree tests whose precondition is `error is None`, under a message
    that reads like a scan failure — a false block on a correct tree, whose
    cheapest repair is to delete the declaration.
    """
    path = REPO_ROOT / "tortoise" / "sdk.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except Exception as e:
        return ({}, f"UNMEASURED(SDK scan failed: {type(e).__name__}: {e})",
                None)

    #: The SDK's declared default for the argument, read from the source rather
    #: than restated here: `entity_type: str = "point"` in
    #: `TortoiseSDK.tortoise_fts_query`. A call that omits the kwarg runs it.
    default_entity_type = "UNKNOWN(no declared default found)"

    def _is_target(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr == VECTOR_LEG_SDK_METHOD
        return isinstance(node, ast.Name) and node.id == VECTOR_LEG_SDK_METHOD

    def _types_for(call: ast.Call) -> list[str]:
        found: list[str] = []
        for kw in call.keywords:
            if kw.arg is None:  # `**{…}` — the keywords are not in the tree
                found.append("UNKNOWN(**kwargs unpacking)")
            elif kw.arg == "entity_type":
                found.append(kw.value.value if isinstance(kw.value, ast.Constant)
                             and isinstance(kw.value.value, str)
                             else f"UNKNOWN({ast.unparse(kw.value)[:40]})")
        return found or [default_entity_type]

    def _in_module_receiver(expr: ast.AST, receivers: frozenset[str]) -> bool:
        """Whether `expr` stands for the enclosing CLASS — i.e. an in-module method reference.

        ⛔ `self` is not the only one (#11397, the UNDER-report half). A `classmethod` reaches its
        own method as `cls.<name>` (and as `<ClassName>.<name>` from anywhere in the class body), and
        `self.__class__.<name>` is the same receiver written the long way; `super()` and `type(self)`
        are the same family and were already accepted. Every one of them was a real reach DROPPED
        with no entry — the silent-short-list direction this channel exists to narrow.

        ⛔ …and every one of them is a claim about the BASE, not about the spelling (#12020 round 6
        review, P3): `type(<anything>)` was accepted as a receiver while its twin
        `other.__class__._helper` is refused two lines below, so the file stated a receiver rule it
        enforced on one spelling and not the other. `type(self)` is an in-module receiver;
        `type(other)` is a FOREIGN class's helper.
        """
        if isinstance(expr, ast.Name):
            return expr.id in receivers
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            if expr.func.id == "super":
                return True
            # ⛔ `type(self)` is the receiver spelled through the type — but ONLY when its ARGUMENT
            # is one (#12020 round 6 review, P3). Accepting ANY `type(…)` call made
            # `type(other)._helper` an in-module reach, which is the FOREIGN object's class — the
            # exact shape the `__class__` arm two lines below refuses for the same reason. The
            # asymmetry published a spurious `declared bound` entry on a complete caller table, on
            # the channel whose over-reports the comment above calls out as making a real
            # declaration ignorable.
            if expr.func.id == "type" and len(expr.args) == 1 and not expr.keywords:
                return _in_module_receiver(expr.args[0], receivers)
            return False
        # `self.__class__` — the same receiver, spelled through the type. ⛔ The BASE must itself be
        # an in-module receiver (`#11397` review): `other.__class__._pool` is a FOREIGN object's
        # class, and accepting any `*. __class__` published a spurious `declared bound` entry on a
        # complete caller table — the cry-wolf direction, the same failure `_pattern_names` closes.
        return (isinstance(expr, ast.Attribute) and expr.attr == "__class__"
                and _in_module_receiver(expr.value, receivers))

    def _reachable_by_name(node: ast.AST, entrant: dict[str, set[str]],
                           shadowed: set[str] | None = None,
                           receivers: frozenset[str] = frozenset({"self"})) -> str | None:
        """The leg-reaching function this expression names, if any.

        Used ONLY to declare a reach this scan cannot resolve — never to add an
        entrant. `self.<name>` and a bare `<name>` are in-module method
        references; `getattr(self, "<name>")` is the same reach with the name
        in a string literal, and `getattr(self, <expr>)` is a reach whose target
        cannot be resolved at all — declared, because declaring adds no entrant
        and a possibly-short caller list is the safe direction to report.
        """
        # ⛔ `shadowed` is the local bindings of the enclosing function: a bare
        # `recall_state = 5` binds the NAME without referring to the method, and
        # declaring it would caveat a complete table — the same cry-wolf failure
        # the resolved-call exclusion removes (#11337 review, P2).
        # ⛔ A STORE/DEL name is a BINDING, not a mention (#11389 review, P2 —
        # a regression introduced by skipping comprehension scopes: the mention
        # walk then reached `[_pool for _pool in rows]` and read the target as a
        # reference, a spurious caveat on a complete table).
        if (isinstance(node, ast.Name) and node.id in entrant
                and isinstance(node.ctx, ast.Load)
                and node.id not in (shadowed or ())):
            return node.id
        # ⛔ `ctx` applies to an Attribute too (#11389 review, P3): `self._pool = v`,
        # `self._pool += v`, `self._pool: T = v` and `del self._pool` are BINDINGS,
        # and publishing one is the same spurious caveat the bare-Name guard
        # prevents.
        if (isinstance(node, ast.Attribute) and node.attr in entrant
                and isinstance(node.ctx, ast.Load)):
            receiver = node.value
            # `self`, and the in-module receivers that stand for it (#11389
            # review, P3): `super()` and `type(self)`. A genuinely FOREIGN
            # receiver (`self.conn.helper(1)`) is excluded HERE — but note the
            # scope of that statement: this channel only. The transitive CLOSURE
            # above matches `func.attr` with no receiver check, so it still names
            # such a caller (pre-existing behaviour, unchanged by #11337). This
            # channel's job is to add the caveat, not to correct the closure.
            if _in_module_receiver(receiver, receivers):
                return node.attr
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "getattr" and len(node.args) in (2, 3)
                and _in_module_receiver(node.args[0], receivers)):
            name = node.args[1]
            if (isinstance(name, ast.Constant) and isinstance(name.value, str)
                    and name.value in entrant):
                return name.value
            if not isinstance(name, ast.Constant):
                # ⛔ The name is not in the tree, so whether this reaches the leg
                # is UNKNOWABLE here — not "no" (#11337 review). Reporting it
                # costs a declaration and prevents the silent-short-list class.
                return f"getattr(self, {ast.unparse(name)[:40]})"
        return None

    def _scan(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        found: set[str] = set()
        # Only THIS function's own body: a nested `def` is its own method, and
        # attributing its call to the enclosing scope would name the wrong one.
        # ⛔ But a nested `class` BODY IS this function's body (#11389 review,
        # P3): it executes when the method does, so a leg call sitting in it is
        # a real fixed-type use — the same doctrine the mention walk follows.
        # Skipping it here left such a call in NEITHER channel: not measured by
        # this walk, and excluded from the mention walk as a call it "owns".
        stack: list[ast.AST] = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(node, ast.Call) and _is_target(node.func):
                found.update(_types_for(node))
            stack.extend(ast.iter_child_nodes(node))
        return found

    # ⛔ TWO PASSES, because the default must be resolved BEFORE any call site
    # is read: a single `ast.walk` reaches `suggest_entry_points` (which omits
    # the kwarg, i.e. runs the default) before it reaches the leg's own
    # signature, so a one-pass version reported
    # `UNKNOWN(no declared default found)` for a call whose type is `point`.
    # An order-dependent derivation is not a measurement.
    functions = [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    leg = next((fn for fn in functions if fn.name == VECTOR_LEG_SDK_METHOD), None)
    if leg is not None:
        # The leg's own signature declares the default. The leg itself is never
        # counted as an ENTRANT — that would name it as its own caller.
        for default, a in zip(
                [None] * (len(leg.args.args) - len(leg.args.defaults))
                + list(leg.args.defaults), leg.args.args, strict=True):
            if a.arg == "entity_type" and isinstance(default, ast.Constant):
                default_entity_type = default.value
        for a, default in zip(leg.args.kwonlyargs, leg.args.kw_defaults,
                              strict=True):
            if a.arg == "entity_type" and isinstance(default, ast.Constant):
                default_entity_type = default.value

    direct: dict[str, set[str]] = {}
    callees: dict[str, set[str]] = {}
    known = {fn.name for fn in functions}
    for fn in functions:
        if fn is leg:
            continue
        types = _scan(fn)
        if types:
            direct[fn.name] = types
        calls: set[str] = set()
        stack = list(fn.body)
        while stack:
            node = stack.pop()
            # Same doctrine as `_scan`: a nested class body runs with this
            # function, so its calls are this function's edges.
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(node, ast.Call):
                func = node.func
                name = (func.attr if isinstance(func, ast.Attribute)
                        else func.id if isinstance(func, ast.Name) else None)
                if name in known:
                    calls.add(name)
            stack.extend(ast.iter_child_nodes(node))
        if calls:
            callees[fn.name] = calls

    # ⛔ ONE HOP IS NOT THE POPULATION (review round 9, P2). A registry tool can
    # reach the leg through a PRIVATE helper: `review_connections` →
    # `_review_add`/`_review_prune` → `_review_pool` → the leg. Keying the scan
    # on the ENCLOSING function named `_review_pool` (not a `TOOL_REGISTRY
    # .sdk_method`) and then dropped the tool with no entry anywhere — a silent
    # hole in the caller list of an approval request. The transitive closure
    # over in-module calls closes that class: a method is an entrant iff any
    # path from it reaches the leg THROUGH A NAME-RESOLVED in-module call, and
    # it carries the entity types found along the paths it can take.
    #
    # ⚠️ DECLARED BOUND (#11337): "name-resolved" is the whole claim. The callee
    # extraction ABOVE reads `func.attr` / `func.id`; the walk below collects
    # mentions instead, so a reach that takes a
    # leg-reaching function BY REFERENCE is not an edge in this graph and the
    # closure cannot traverse it. The forms are not a list to keep current —
    # `_safe(self._review_pool, …)`, a `key=`/callback, `functools.partial`,
    # `getattr(self, <name>)`, an alias, a container, a bare `return` — the
    # rule is that the function is MENTIONED without being called — anywhere in
    # a function BODY, and not shadowed by a function-scope binding.
    # ⚠️ OUTSIDE THE WALK, and named rather than implied: a nested `def`'s
    # decorators and parameter DEFAULTS (evaluated when the outer method runs —
    # `def inner(cb=self._review_pool)` IS a real reach), and a comprehension's
    # own binding targets. Those are not reported, so the census doc says so too;
    # the class-definition-time argument that would justify excluding a METHOD
    # signature's default does not apply to a nested def, and the previous
    # comment wrongly used it for both. (A mention INSIDE a comprehension body
    # IS walked and IS reported — EXCEPT a `Load` that reuses THAT comprehension's
    # own target name: the target binds in the comprehension's own scope, so such
    # a `Load` is the comprehension's binding, not the enclosing method's
    # (#11389 review, P3).)
    # ⛔ `#11397` CLOSED the scope model in `_shadowed_names`: `*args`/`**kwargs`, a nested
    # `def`/`class` NAME, `match` patterns and `del` all bind a name in this scope, so a later
    # mention of it is not a reach. ⛔ NOT a lambda parameter — it binds inside the lambda only,
    # and `_shadowed_names` deliberately refuses it (its own docstring carries the reason and the
    # measurement: seeded here, a genuine mention of the same name ELSEWHERE in the method is
    # suppressed — the silent-short-list direction). A lambda parameter is modelled where it
    # belongs, in the mention walk (`lam_bound`), and `lambda_param_does_not_shade_the_body` pins
    # the difference — this sentence said "lambda parameters" and asserted the suppression the
    # code refuses (`#12020` round 7 review P3). What is STILL not modelled, and named rather than
    # implied: `global`/`nonlocal` (they rebind a name whose scope this walk does not track) — those
    # produce a spurious entry rather than a missed one. The UNDER-report half was closed in
    # `_in_module_receiver`: `cls.<name>`, `<Class>.<name>`, `self.__class__.<name>`
    # and `getattr(self.__class__, '<name>')` are in-module receivers, alongside the
    # `self` / `super()` / `type(self)` forms. Under-
    # reporting is the dangerous direction for a surface an owner approves, so
    # the shape is REPORTED through the same `UNMEASURED` channel the handler
    # scan uses for its own bound (see `by_reference` below) instead of being
    # dropped. It is deliberately not GUESSED into the entrant set: bare
    # attribute-name matching would also over-attribute a foreign receiver
    # (`self.conn.helper(1)`), and a guess dressed as a measurement is the class
    # this instrument exists to refuse.
    changed = True
    while changed:
        changed = False
        for name, calls in callees.items():
            reach = set(direct.get(name, set()))
            for callee in calls:
                reach |= direct.get(callee, set())
            if not reach <= direct.get(name, set()):
                merged = direct.get(name, set()) | reach
                if merged != direct.get(name):
                    direct[name] = merged
                    changed = True

    # ⛔ The declared bound, MADE OBSERVABLE (#11337). A method that hands a
    # leg-reaching function to another call instead of calling it cannot be
    # resolved by a `Call.func` scan — so if that shape is present the caller
    # list is SHORT, and the only honest report is to say so. Emitted through
    # the `UNMEASURED` channel the caller already prints, so it rides beside the
    # tools rather than in a docstring nobody reads at report time.
    # ⛔ MEASURED at this head, against the SOURCE: `tortoise/sdk.py` holds
    # exactly ONE by-reference shape — `volunteer_context`'s
    # `_search_fn=self.tortoise_fts_query` — so this does NOT stay empty and a
    # clean run DOES publish a declared-bound line. Grepping for `_safe(`
    # answers a SPELLING, not the shape; that inference is what made an earlier
    # version of this comment certify the opposite of the truth, and the
    # cheapest repair for a reader who trusted it would be to delete the
    # declaration as a false positive. A previous cycle read five entries off this
    # scan's output and published them as "LIVE" — they were all the
    # resolved-call false positive above, which is why the negative pin exists
    # beside the positive one: the instrument's own output is not evidence about
    # itself.
    # ⛔ EVERY NODE, not a set of positions (#11337 review, P3). Naming the
    # shapes that carried the reach — a call argument, a `key=`/callback, a
    # `functools.partial`, a `getattr`, a plain `ast.Assign` — pinned only the
    # spellings the fixture happened to write, while `f: T = self._pool`, a
    # walrus, a container (`[self._pool]`), an `if`-expression and a bare
    # `return self._pool` were all still dropped with no entry. A mention of an
    # entrant by name IS the fact this channel reports, whatever syntax carries
    # it, so the rule is the mention — which is also the only rule that cannot
    # go stale when the SDK's shape changes.
    # ⛔ NOT SKIPPING ENTRANTS (#11337 review, P2). This used to skip any
    # function already in `direct`, on the reasoning that it is named anyway.
    # It is — but its ENTITY-TYPE SET is not: `direct[name]` is what
    # `vector_leg_surface` publishes as `entity_types`, so a method that calls
    # one leg-reaching helper and PASSES another lost the second helper's types
    # with nothing saying so. The list being complete is not the claim; the set
    # is. Only the leg itself is skipped (it is not its own caller).
    #
    # ⛔ AND A RESOLVED CALL IS NOT A BY-REFERENCE REACH (#11337 review, P0).
    # `_reachable_by_name` matches a `self.<entrant>` Attribute, and a plain
    # call's own `func` IS such an attribute — so `self._review_pool(scope)`,
    # which the closure above has already traversed, was being declared as an
    # unresolved reference. Measured: every one of the five entries this scan
    # produced on the real `tortoise/sdk.py` was that false positive, and the
    # published caveat said the caller table might be short when it was not —
    # the cry-wolf failure that makes a real declaration ignorable, produced by
    # the very channel meant to prevent it. The `func` of a `Call` is therefore
    # excluded: the closure owns it.
    #: ⛔ THE LEG IS IN THE MENTION SET (#11389 review, P1). `direct` excludes it
    #: (it is not its own caller), but a mention OF the leg is the by-reference
    #: case in its purest form — `_search_fn=self.tortoise_fts_query` in
    #: `volunteer_context` passes the leg itself into the volunteer pipeline, which
    #: calls it with `entity_type="point"`. Without the leg in this set that reach
    #: was neither traversed (not a `Call.func`) NOR declared, and three artifacts
    #: asserted no such shape existed. A name-resolved CALL of the leg is still
    #: excluded, by `call_funcs` above — that is the closure's.
    def _pattern_names(pattern: ast.AST) -> set[str]:
        """The names a `match` PATTERN binds (`case _pool:` / `case [_pool, *rest]:`).

        ⛔ A pattern is a BINDING, not a mention (#11397, the OVER-report half): reading
        `case _pool: return _safe(_pool)` as a reference to the method published a spurious
        `declared bound` entry on a COMPLETE caller table — the cry-wolf failure that makes a real
        declaration ignorable. Collected off `MatchAs.name` / `MatchStar.name` / `MatchMapping.rest`,
        which is where Python binds; a dotted `MatchValue` binds nothing.
        """
        names: set[str] = set()
        for sub in ast.walk(pattern):
            for attr in ("name", "rest"):
                value = getattr(sub, attr, None)
                if isinstance(value, str):
                    names.add(value)
        return names

    def _parameter_names(args: ast.arguments) -> set[str]:
        """Every name a parameter list binds — including `*args` / `**kwargs`.

        ⛔ The star names are carried on the NODE (`args.vararg` / `args.kwarg`), never as a
        `Name(Store)`, which is why a syntactic `Store` walk alone missed them (`#11397`).
        """
        names = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs}
        for star in (args.vararg, args.kwarg):
            if star is not None:
                names.add(star.arg)
        return names

    def _shadowed_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        """Every name `fn`'s OWN scope binds — and therefore every mention that is not a reach.

        ⛔ The scope model `#11397` found incomplete, closed here in the OVER-report direction: each
        of these shapes bound a name the walk did not know about, so a LATER mention of the same
        name inside the method was published as a by-reference reach on a caller table that was
        already complete:

        * `*args` / `**kwargs` (the node carries them in `fn.args.vararg` / `kwarg`, never as a
          `Name(Store)`);
        * a nested `def`'s / `class`'s NAME (it binds here; its BODY is its own scope, so it is not
          descended into — the reason `mentions_past_a_NESTED_shadow` must stay declared);
        * a `match` pattern — a capture name binds in the FUNCTION's scope, so it belongs here;
        * `del <name>` — `Name(ctx=Del)` binds the name as a local exactly as a `Store` does.

        ⛔ A `lambda`'s parameters are NOT here, and the exclusion is the same rule the comprehension
        scopes above already follow: a lambda parameter binds in the LAMBDA's scope only, so adding it
        to this set suppressed a genuine mention of the same name ELSEWHERE in the method — the
        silent-short-list direction, reproduced by an anti-cry-wolf fix. It is tracked as a SCOPE in
        the mention walk below (`#11397` review), which kills the spurious reach inside the lambda
        without shading the enclosing body.

        Not modelled, and named rather than implied: `global` / `nonlocal` (they rebind a name whose
        scope this walk does not track). Both are OVER-reports at worst, and a foreign receiver that
        happens to be named exactly like the enclosing class is the same direction.

        ⛔ …and the PEP 572 CONTAINING-SCOPE half of the comprehension skip below (`#12182` review,
        P3). This walk `continue`s past a comprehension subtree, but a walrus INSIDE one binds in the
        CONTAINING scope, not the comprehension's — so `[(_pool := r) for r in rows]` followed by a
        mention of `_pool` is published as a genuine by-reference reach. That is the OVER-report
        direction (a cry-wolf caveat on an otherwise complete table), i.e. the safe side, which is
        why it is disclosed here rather than fixed in a lane that came to land something else. It is
        the same asymmetry `_NEW_SCOPE_NODES`' comment names as "the PEP 572 containing-scope rule
        absent THERE", and the LAMBDA half of that asymmetry is what this change fixes; the
        comprehension half is tracked separately as `#12306`.
        """
        shadowed: set[str] = set(_parameter_names(fn.args))
        for sub in list(fn.body):
            stack_s = [sub]
            while stack_s:
                n = stack_s.pop()
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef)):
                    # The NAME binds here (#11397); the body does not.
                    shadowed.add(n.name)
                    continue
                # ⛔ NOT a comprehension target: `[x for _pool in …]` binds in the
                # comprehension's OWN scope, so treating it as a function local
                # suppresses a genuine mention elsewhere in the body — the
                # under-report direction this guard exists to narrow, not create
                # (#11389 review). Comprehension scopes are skipped entirely.
                if isinstance(n, _COMPREHENSION_NODES):
                    continue
                # ⛔ AND a LAMBDA is its own scope too (`#12020` round 8 cycle 6, P3). The two skips
                # above were the only ones, so the walk descended into a lambda BODY and a walrus
                # there (`f = lambda: (_pool := 1)`) landed in the METHOD's shadow set and suppressed
                # a genuine by-reference mention of `_pool` further down — the UNDER-report
                # direction, and the same asymmetry `#11397` closed one spelling over (nested `def`
                # body vs comprehension body). `dis` confirms the lambda's walrus is `STORE_FAST` in
                # the lambda, leaving the enclosing binding untouched. A lambda binds no NAME here,
                # so there is nothing to add before `continue`.
                if isinstance(n, ast.Lambda):
                    # ⛔ …but its DEFAULTS are evaluated in the ENCLOSING scope, so a walrus there DOES
                    # bind here (`symtable`: `f = lambda v=(_p := 1): v` puts `_p` in the METHOD's
                    # locals, and the lambda's in `v` only). Skipping the whole node made this walk
                    # disagree with the mention walk, which already walks lambda defaults
                    # unwidened — and it traded the correct verdict for the body case (round 8
                    # cycle 7, P3: the default spelling was shadowed before the body fix and was
                    # published as a reach after it). Walk the enclosing-scope half, THEN stop.
                    stack_s.extend(n.args.defaults)
                    stack_s.extend(d for d in n.args.kw_defaults if d is not None)
                    continue
                if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
                    shadowed.add(n.id)
                # ⛔ These bind a name on the NODE, not as `Name(Store)`
                # (#11389 review, P3): `except X as _pool` keeps the name in
                # `ExceptHandler.name`, and `import _pool` in the alias. A local
                # that reuses an entrant's name is not a reach either way.
                elif isinstance(n, ast.ExceptHandler) and n.name:
                    shadowed.add(n.name)
                elif isinstance(n, (ast.Import, ast.ImportFrom)):
                    for alias in n.names:
                        bound = alias.asname or alias.name.split(".")[0]
                        shadowed.add(bound)
                elif getattr(ast, "match_case", None) and isinstance(
                        n, ast.match_case) and n.pattern is not None:
                    shadowed |= _pattern_names(n.pattern)
                stack_s.extend(ast.iter_child_nodes(n))
        return shadowed

    #: Which class a method is defined in — the receiver the `cls.` / `<Class>.` shapes name
    #: (#11397). Direct methods only: a nested `def` is its own scope, and no shape here reaches it.
    enclosing_class: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    enclosing_class[id(sub)] = node.name

    mentionable: dict[str, set[str]] = {**direct, VECTOR_LEG_SDK_METHOD: set()}
    by_reference: dict[str, set[str]] = {}
    for fn in functions:
        if fn is leg:
            continue
        # ⛔ ONLY A NAME-RESOLVED CALL'S `func` IS THE CLOSURE'S (#11389 review,
        # P2). Excluding every `Call.func` also excluded `getattr(self, n)(…)`,
        # whose func is itself a `Call`: the closure cannot resolve that call,
        # so the reach was neither traversed NOR declared — the silent-short-list
        # class in the dangerous direction, hidden by the guard against false
        # alarms. Only `Attribute`/`Name` funcs (the forms `calls` extracts) are
        # excluded; anything else stays visible to the mention walk.
        call_funcs = {id(c.func) for c in ast.walk(fn)
                      if isinstance(c, ast.Call)
                      and isinstance(c.func, (ast.Attribute, ast.Name))}
        # ⛔ SCOPED TO THE BODY WALK BELOW, not `ast.walk(fn)` (#11337 review,
        # P2). The whole-subtree walk collected a NESTED def's locals, so a
        # nested `_review_pool = 5` suppressed a genuine mention in the
        # ENCLOSING body — the silent-short-list direction this channel exists
        # to prevent, produced by the guard against false alarms.
        # ⚠️ NOT the same rule as the mention walk, and the difference is
        # deliberate (#11389 review, P3): this walk skips `ClassDef` — a class
        # namespace is not FUNCTION scope, so a class-body binding must not
        # suppress an enclosing mention — while the mention walk descends into a
        # class body, because a mention there IS a real reach. The two disagree
        # about `class` on purpose, and that disagreement is now the DECLARED
        # residual rather than a `#11397` placeholder: a class-body binding
        # reusing an entrant's name is still an OVER-report (`#11397` closed the
        # function-scope names, not this one), as is a `global`/`nonlocal`
        # rebinding. Both are over-reports, the safe direction. `#11397` DID
        # close `*args`/`**kwargs`, nested `def`/`class` NAMES, `match` patterns
        # and `del` (`_shadowed_names`), the lambda's OWN parameter scope (as a
        # scope here in the mention walk, not as a function-wide name — a lambda
        # parameter must not shade the enclosing body), and the
        # receiver set (`_in_module_receiver`).
        shadowed: set[str] = _shadowed_names(fn)
        # The in-module receivers for THIS method (#11397): `self`, `cls` (a classmethod's own
        # first parameter), `super()`, `type(self)` and `<EnclosingClass>`.
        receivers = {"self"}
        positional = fn.args.posonlyargs + fn.args.args
        if positional and positional[0].arg == "cls":
            receivers.add("cls")
        if id(fn) in enclosing_class:
            receivers.add(enclosing_class[id(fn)])
        receivers_frozen = frozenset(receivers)
        # ⛔ A COMPREHENSION'S OWN BINDINGS SHADOW WITHIN IT (#11389 review,
        # P2). `shadowed` above skips comprehension subtrees ON PURPOSE — a
        # comprehension target binds in its own scope, so it must not suppress a
        # mention elsewhere in the enclosing body. But this walk DESCENDS into
        # the comprehension, where that target is exactly the binding a `Load`
        # refers to; without the scope, `[_review_pool for _review_pool in
        # rows]` and `[r for _review_pool in rows if _review_pool]` each read as
        # a mention of the enclosing method's name.
        stack: list[tuple[ast.AST, frozenset[str]]] = [
            (n, frozenset()) for n in fn.body]
        while stack:
            node, comp_bound = stack.pop()
            # ⛔ A nested `class` BODY IS WALKED (#11389 review, P3): it executes
            # when the enclosing method does, and `self` inside it resolves to that
            # method's — so `class K: cb = _safe(self._review_pool)` is a real
            # by-reference reach. Only nested FUNCTIONS are their own scope here.
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if id(node) not in call_funcs:
                reached = _reachable_by_name(node, mentionable,
                                             shadowed | comp_bound, receivers_frozen)
                if reached:
                    by_reference.setdefault(fn.name, set()).add(reached)
            if isinstance(node, _COMPREHENSION_NODES):
                # ⛔ The OUTERMOST `for`'s ITERABLE is evaluated in the
                # ENCLOSING scope, not the comprehension's (#11389 review, P3):
                # `[x for _pool in _pool]` iterates the METHOD's `_pool`, so a
                # mention there is a real reach and suppressing it was an
                # under-report. Only the later `for` clauses and the element
                # live inside the comprehension's own scope.
                here = comp_bound | _comprehension_targets(node)
                for f in ("elt", "key", "value"):
                    child = getattr(node, f, None)
                    if child is not None:
                        stack.append((child, here))
                for i, gen in enumerate(getattr(node, "generators", ())):
                    stack.append((gen.iter, comp_bound if i == 0 else here))
                    stack.append((gen.target, here))
                    for cond in getattr(gen, "ifs", ()):
                        stack.append((cond, here))
                continue
            # ⛔ A LAMBDA's PARAMETERS SHADOW WITHIN THE LAMBDA ONLY (#11397 review). The same
            # rule the comprehension above follows, for the same reason: a parameter binds in the
            # LAMBDA's scope, so treating it as a function-wide local suppressed a genuine mention
            # of the same name elsewhere in the method — the silent-short-list direction. Its
            # DEFAULTS are evaluated in the ENCLOSING scope (like the outer `for` iterable), so
            # they are walked unwidened.
            if isinstance(node, ast.Lambda):
                # ⛔ AND THE BODY'S OWN BINDINGS (`#12182` review P3): a walrus in the lambda body
                # binds in the LAMBDA, so a mention of that name later in the SAME lambda is not a
                # method reach. Parameters were threaded and body targets were not, so
                # `lambda: (_safe((_p := 1)), _safe(_p))` was published as a by-reference use of the
                # method's `_p` — the cry-wolf direction. Mirrors `comp_bound`'s rule one scope over.
                lam_bound = (comp_bound | _parameter_names(node.args)
                             | _lambda_body_bindings(node.body))
                for default in node.args.defaults:
                    stack.append((default, comp_bound))
                for default in node.args.kw_defaults:
                    if default is not None:
                        stack.append((default, comp_bound))
                stack.append((node.body, lam_bound))
                continue
            for child in ast.iter_child_nodes(node):
                stack.append((child, comp_bound))
    declaration = None
    if by_reference:
        # ⛔ Every TARGET, not just the first: a method can take two different
        # leg-reaching helpers by reference, and a per-method single string
        # silently dropped the second (#11337 review, P2).
        named = ", ".join(f"{fn} ({', '.join(sorted(targets))})"
                          for fn, targets in sorted(by_reference.items()))
        # ⛔ `declared bound:` is a MACHINE-READABLE marker, not decoration: the
        # published entry carries the same dict shape and `UNMEASURED(` prefix
        # as a scan failure, so without it a consumer cannot tell "the scan ran
        # and has a known edge" from "the scan could not run" (#11337 review).
        # The prose is count-neutral so one entry does not read ungrammatically.
        declaration = (
            f"UNMEASURED(declared bound: {named} — a leg-reaching function is "
            "taken by reference here, which this scan follows as a name-resolved "
            "call only; the caller list and its entity-type set may be short by "
            "that reach)")
    return {name: direct[name] for name in sorted(direct)}, None, declaration


def _handlers_forwarding_entity_type() -> tuple[set[str], str | None]:
    """MCP handlers that pass `entity_type` into `tortoise_fts_query`.

    Both call shapes are accepted: `graph.tortoise_fts_query(…, entity_type=…)`
    (the attribute IS the callee) and `_safe(graph.tortoise_fts_query, …,
    entity_type=…)` (the attribute is the first ARGUMENT — the shape every
    `_safe`-wrapped handler in this repo uses). A scan that only matched the
    first would miss `tortoise_search`, the tool the claim is primarily about.

    ⚠️ **DECLARED BOUND: this names handlers that call it DIRECTLY.** A handler
    that delegates to a helper which forwards the argument is NOT named — the
    HELPER's name is, and since it is not a registry tool it lands in the
    `UNMEASURED(handler not in TOOL_REGISTRY …)` entry beside the real tools
    rather than vanishing. `**{…}` keyword unpacking is likewise unmatched. At
    this head neither shape exists — the two module-level handlers in
    `mcp_server.py` that forward `entity_type` are the whole population of THIS
    SCAN, and a new one is REPORTED, not silently dropped, because the unmatched
    name lands in that `UNMEASURED` entry. Stated rather than claimed complete:
    this scan's promise is over what a walk of the tree can see, and it is one of
    THREE sources — a tool whose SDK method reaches the leg for a FIXED
    `entity_type` is named by :func:`_sdk_methods_on_vector_leg`, because it
    appears in no handler that forwards the argument (review round 7, P1).

    Returns `(names, error)`; `error` is the reason when the scan could not be
    taken, so the caller reports it instead of reading an empty set as "no tool
    is affected".
    """
    path = REPO_ROOT / "tortoise" / "mcp_server.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except Exception as e:
        return set(), f"UNMEASURED(handler scan failed: {type(e).__name__}: {e})"

    names: set[str] = set()

    def _is_target(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr == VECTOR_LEG_SDK_METHOD
        return isinstance(node, ast.Name) and node.id == VECTOR_LEG_SDK_METHOD

    def _calls_with_entity_type(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        # Only THIS function's own body — a nested `def` is its own handler and
        # attributing its call to the outer scope would name the wrong tool.
        # A nested CLASS body is this handler's body (same doctrine as `_scan`).
        stack: list[ast.AST] = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(node, ast.Call):
                passes_entity_type = any(k.arg == "entity_type"
                                         for k in node.keywords)
                targets = _is_target(node.func) or any(
                    _is_target(a) for a in node.args)
                if passes_entity_type and targets:
                    return True
            stack.extend(ast.iter_child_nodes(node))
        return False

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and _calls_with_entity_type(node):
            names.add(node.name)
    return names, None


def vector_census(graph, graph_name: str, at: str | None = None,
                  graph_names: list[str] | None = None,
                  uri_graph_name: str | None = None) -> dict:
    """`stored` / `indexed` / `unindexed` + bytes, per label, on a NAMED graph.

    Reads the engine's own catalogue (`CALL db.indexes()`); stores nothing.
    Every field is either measured or the string ``UNMEASURED(<why>)`` — never
    `0`, because "no rows" and "could not read" are different facts and this
    issue exists because a figure was quoted without either.
    """
    at = at or datetime.now(UTC).isoformat(timespec="seconds")
    # ⛔ A catalogue read on a graph NAME that does not exist MATERIALISES an
    # empty graph server-side (measured by this file's own verification:
    # `GRAPH.LIST` gained `tortoise_test_matrix` after `--census --graph
    # tortoise_test_matrix`). That is a write, in a tool whose whole doctrine is
    # "stores nothing" — and it reads as a measured zero for a graph that is not
    # there, the exact conflation this instrument exists to prevent. So the NAME
    # is proved to exist BEFORE any query is issued.
    # ⛔ The handle is selected by `graph_name` (the name this row will carry),
    # never by the URI path alone: measuring one graph and labelling another is
    # how a census reads as measured without being reproducible (this tool's own
    # review, P1 — it printed `Point stored=0` for a graph holding 50 vectors).
    # `uri_graph_name` is recorded so a reader can see both.
    if graph_names is None:
        return {"graph": graph_name, "at": at, "labels": {},
                "catalogue": "UNMEASURED(graph existence not provable — pass "
                             "graph_names; a catalogue read on a missing name "
                             "CREATES the graph)",
                "command": CENSUS_COMMAND}
    if graph_name not in graph_names:
        return {"graph": graph_name, "at": at, "labels": {},
                "catalogue": f"UNMEASURED(graph {graph_name!r} does not exist on "
                             f"this engine: {sorted(graph_names)})",
                "command": CENSUS_COMMAND}
    try:
        rows = _read(graph, "CALL db.indexes()").result_set
    except Exception as e:
        return {"graph": graph_name, "at": at, "labels": {},
                "catalogue": f"UNMEASURED({type(e).__name__}: {e})",
                "command": CENSUS_COMMAND}

    # ⛔ `{indexed} | {served}` is NOT the population: a label that stores
    # vectors, has no index AND no query path is the worst class this census is
    # for, and drawing the population from the two things it compares omits it
    # by construction (this tool's own review, P1 — a `:Chunk` with 2 stored
    # embeddings never appeared). The graph's own labels are the population.
    indexed: dict[str, list[dict]] = {}
    #: label → {KIND: [fields]} — EVERY index kind the catalogue reports for the
    #: label, not only VECTOR. `#11088` §3.1 asks whether a label carries a
    #: FULLTEXT index (it decides whether a lexically-matching query survives a
    #: vector removal), and the census said "a run settles it" while parsing
    #: VECTOR rows only — so the deciding datum was not in the answer (review
    #: round 7, P2). Recorded from the same rows, at no extra query cost.
    index_kinds: dict[str, dict[str, list[str]]] = {}
    #: (label-or-None, reason) — matched by LABEL, so a short row (`['Point']`)
    #: is still attached to its label instead of being lost in a repr.
    unreadable: list[tuple[str | None, str]] = []
    for row in rows or []:
        try:
            label, types = row[0], row[2]
        except (IndexError, TypeError):
            row_label = row[0] if isinstance(row, (list, tuple)) and row else None
            unreadable.append((row_label, f"short row {repr(row)[:60]}"))
            continue
        if not isinstance(types, dict):
            unreadable.append((label, f"types cell is {type(types).__name__}"))
            continue
        for fld, kinds in types.items():
            if isinstance(kinds, (list, tuple, set)):
                for kind in sorted({str(k).upper() for k in kinds}):
                    index_kinds.setdefault(label, {}).setdefault(
                        kind, []).append(fld)
            if isinstance(kinds, (list, tuple, set)) and any(
                str(k).upper() == "VECTOR" for k in kinds
            ):
                opts = row[3] if len(row) > 3 and isinstance(row[3], dict) else {}
                dim = None
                try:
                    dim = (opts.get(fld) or {}).get("dimension")
                except AttributeError:
                    dim = None
                stats = row[8] if len(row) > 8 and isinstance(row[8], dict) else {}
                # ⛔ These counters describe the row's FULLTEXT bookkeeping
                # (measured: docTableSize / docTrieSize / invertedSize / …),
                # NOT the vector index — a live HNSW holding 76,800 B of
                # payload reported 5,150 B, all of it fulltext. Reported under
                # their real name so the figure cannot be read as a vector size.
                engine_bytes = {k: v for k, v in stats.items()
                                if isinstance(v, int) and k.endswith("Size")} or None
                # A LIST per label: a label with vector indexes on two fields
                # must not have one silently overwrite the other.
                indexed.setdefault(label, []).append({
                    "field": fld,
                    "dimension": dim if dim is not None else "UNMEASURED(no dimension in options)",
                    "engine_catalogue_counters_FULLTEXT_NOT_VECTOR": engine_bytes
                    if engine_bytes is not None
                    else "UNMEASURED(no size counters in the catalogue row)",
                })

    try:
        graph_labels = [r[0] for r in (_read(graph, "CALL db.labels()").result_set or [])]
        population_source = "CALL db.labels()"
    except Exception as e:
        # ⛔ NOT a narrowed fallback to `indexed | served`: that is the very
        # population bug this census exists to remove, and it silently drops
        # the stored-no-index-no-query-path class (review round 3, P2). A
        # population that could not be read is a measurement that did not
        # happen.
        return {"graph": graph_name, "at": at, "labels": {},
                "catalogue": f"UNMEASURED(population read failed: "
                             f"{type(e).__name__}: {e})",
                "population": "UNMEASURED(CALL db.labels() failed)",
                "command": CENSUS_COMMAND, "uri_path_graph": uri_graph_name,
                "unreadable_catalogue_rows": unreadable}

    labels: dict[str, dict] = {}
    for label in sorted(set(graph_labels) | set(indexed) | served_labels()):
        try:
            res = _read(
                graph,
                f"MATCH (n:{_cypher_label(label)}) "
                f"WHERE n.embedding IS NOT NULL RETURN count(n)",
            ).result_set
            stored = int(res[0][0])
        except Exception as e:
            stored = f"UNMEASURED({type(e).__name__}: {e})"
        # ⛔ A row we could not read and could not ATTRIBUTE (no label cell at
        # all — `[]`, or a label cell that is not the label string, e.g. `None`)
        # is not "this label's row" and it is not NO label's row: it is EVERY
        # label's. Keying it on `None` and matching `lab == label` dropped it
        # for every label — `label` is always a str (the population is
        # `graph_labels | indexed | served_labels()`), so the filter was empty
        # everywhere and BOTH columns took the MEASURED branch: a label printed
        # `indexed=False, unindexed=stored` ("this label has no index, and all N
        # of its vectors are unindexed") while the catalogue that would have
        # said otherwise was a row this code could not read. That is the exact
        # inversion of the contract stated three lines below and in the
        # function docstring — `stored`/`indexed` are "either measured or
        # `UNMEASURED(<why>)` — never `0`, because 'no rows' and 'could not
        # read' are different facts" (round-23 review, P3, measured with
        # `catalogue=[[]]`). An unattributable row therefore holds EVERY label's
        # two columns at `UNMEASURED`, the same safe direction the attributable
        # case already takes.
        unreadable_here: list[str] = []
        for lab, why in unreadable:
            if lab is None:
                # The reason alone. Prefixing it with `None: ` would read as a
                # label literally named `None` — the printer already formats
                # this tuple the same way (`lab is None` → `why`).
                unreadable_here.append(why)
            elif lab == label:
                unreadable_here.append(f"{lab}: {why}")
        found = indexed.get(label) or []
        # ⛔ An index on the LABEL is not an index on the COLUMN counted here.
        # `field` was already read and used to be ignored: a `(Source:vec)`
        # index made a `Source.embedding` vector report `indexed=True`
        # (this tool's own review, P1 — measured on a live engine).
        covering = [ix for ix in found if ix["field"] == "embedding"]
        idx = covering[0] if covering else (found[0] if found else None)
        dim = idx["dimension"] if covering and isinstance(idx["dimension"], int) else None
        # The stored WIDTH is probed once, before either column is written:
        # `unindexed` must not claim "covered" when the index and the stored
        # vectors disagree on dimension (the `#4280` class), nor when either
        # number is unreadable (review round 7, P2), and the payload is derived
        # from the same number.
        width = None
        width_reason: str | None = None
        width_samples = 0
        if isinstance(stored, int) and stored > 0:
            try:
                # `size(n.embedding)` is REJECTED on a vecf32 column, so the
                # vector is fetched and measured here (measured: every payload
                # read UNMEASURED before this).
                #
                # ⛔ MORE THAN ONE ROW, because one row's width is not the
                # label's: a graph that went through an `EMBEDDING_DIM`
                # rotation holds vectors of two widths, and `stored x width`
                # then reports one row's size multiplied across every row —
                # wrong in an unbounded direction, in the figure #11088 exists
                # to produce, with nothing marking it as estimated (review
                # round 7, P2; measured 5x1024 + 1x384 → 24,576 B reported for
                # a true 22,016 B). ⚠️ A covering index does NOT make the
                # disagreement impossible — measured: an index of dimension
                # 384 over a label holding one 384-wide and five 1024-wide
                # rows publishes `stored x dimension` on a 384-majority
                # sample and refuses (`stored widths disagree`) on a mixed
                # one, so a disagreement is BOTH arms' hazard. What the
                # covering arm adds is a cross-check, not an invariant: it
                # publishes `stored x dimension` only where the PROBED width
                # agrees with the index dimension (`probed width W agrees`)
                # and refuses otherwise. The census never establishes that an
                # indexed label holds a single width, so that invariant is
                # not assumed here — census doc §2 states the same.
                probe = _read(
                    graph,
                    f"MATCH (n:{_cypher_label(label)}) "
                    f"WHERE n.embedding IS NOT NULL RETURN n.embedding "
                    f"LIMIT {WIDTH_PROBE_SAMPLES}",
                ).result_set
                seen = [len(r[0]) for r in (probe or [])
                        if r and r[0] is not None]
                widths = set(seen)
                width_samples = len(seen)
                if len(widths) == 1:
                    width = widths.pop()
                elif len(widths) > 1:
                    width_reason = ("stored widths disagree ("
                                    + ", ".join(str(w) for w in sorted(widths))
                                    + "), so stored x width is not a figure")
            except Exception:
                width = None
        if isinstance(stored, str):
            # ⛔ THE SAME MASKING, ONE BRANCH UP (#11389 review, P2). The
            # two-cause rule below was wired only to the `dim`/`width` pair, so
            # a row whose stored-count read FAILED **and** whose covering index
            # `dimension` was unreadable still reported the count ALONE, with
            # `indexed: true` beside it — the identical round trip this change
            # exists to remove: repair the count, re-run, be refused again on
            # the dimension, never told both causes existed. Measured with a
            # fake that raises on `count(n)`.
            # ⚠️ The WIDTH is deliberately NOT named here, unlike the
            # dim/width arm: a width probe can only measure rows, and the count
            # is exactly the fact that could not be read, so "no rows, nothing
            # to probe" and "the probe failed" are indistinguishable and naming
            # it would be a guess. The `dimension` is a CATALOGUE cell and
            # independent of the count, so it is a cause we can name.
            # The single-cause text is byte-identical to before.
            unindexed = (
                "UNMEASURED(stored count unreadable and the index dimension "
                "unreadable)" if covering and dim is None
                else "UNMEASURED(stored count unreadable)")
        elif covering and width is not None and dim is not None and width != dim:
            unindexed = f"UNMEASURED(index dim {dim} != stored width {width})"
        elif covering and stored != 0 and (width is None or dim is None):
            # ⛔ A covering index is not a PROVED coverage. `unindexed = 0`
            # claims every stored vector is inside the index, and that claim
            # needs BOTH numbers: the index's dimension and the stored width.
            # This branch is the `#4280` disagreement one step weaker — the
            # inputs are not known, so they cannot be compared — and it used to
            # fall through to `0`, printing a measured-looking figure beside a
            # `payload` column that said `UNMEASURED` (review round 7, P2).
            # The dimension is REQUIRED in a vector index's OPTIONS
            # (docs.falkordb.com › Indexing › Vector Index), so an absent one is
            # an unreadable catalogue cell, not a label with no dimension;
            # `width` is None when the vecf32 probe failed or returned nothing.
            # ⛔ NAME BOTH CAUSES WHEN THERE ARE TWO (#11337). This used to
            # compute the cause from every unmeasured input and then REASSIGN
            # it to the width cause alone, so a row whose index `dimension` was
            # unreadable AND whose sampled widths disagreed reported only the
            # width: a reader repairs the width probe, re-runs, is refused again
            # with different text, and is never told the second cause exists.
            # The single-cause texts are unchanged.
            causes: list[str] = []
            if dim is None:
                causes.append("the index dimension unreadable")
            if width is None:
                causes.append(f"the stored width ({width_reason})"
                              if width_reason else "the stored width unreadable")
            unindexed = ("UNMEASURED(coverage not provable: "
                         + " and ".join(causes) + ")")
        elif covering:
            unindexed = 0
        else:
            unindexed = stored
        if isinstance(stored, int) and stored == 0:
            payload = {"derived_payload_B": 0, "how": "no stored vectors on this label"}
        elif unreadable_here:
            # ⛔ The catalogue row could not be read, so COVERAGE is unknown —
            # and `not covering` cannot tell "no index" from "an index we could
            # not see" (`covering` is empty for both). `how` may not say either
            # way, and the byte figure refuses for the same reason `indexed`
            # and `unindexed` already do (review round 1, P2: the row said
            # `indexed: UNMEASURED(...)` and, one field over, "NO covering
            # index" — a coverage fact it had not measured).
            # ⛔ BUT A FAILED CATALOGUE READ DOES NOT CANCEL WHAT THE WIDTH
            # PROBE MEASURED (#11389 review, P2). The probe is an independent
            # read and its disagreement is a MEASURED fact; discarding it made
            # a reader repair the catalogue, re-run, and be refused again on
            # the width — the same round trip, in the one arm the previous
            # enumeration did not count. Measured before the fix: `disagree`
            # appeared nowhere in the row while the probe had returned both
            # widths. The catalogue text is otherwise unchanged.
            payload = {"derived_payload_B": (
                           "UNMEASURED(the catalogue row was unreadable, so "
                           "coverage is not provable"
                           + (f"; {width_reason}" if width_reason else "")
                           + ")"),
                       "how": (f"catalogue row unreadable: {unreadable_here[0]}"
                               + ("; the width probe did run" if width_reason
                                  else ""))}
        elif width is None:
            # ⛔ The refusal, BEFORE the index is consulted: without a measured
            # width there is no byte figure, indexed or not — and when the probe
            # saw more than one width, the reason is that, not "unprobeable".
            # ⛔ NAME BOTH CAUSES HERE TOO (#11389 review, P2). The two-cause
            # rule reached `unindexed` but stopped one branch short of the BYTE
            # FIGURE: with a covering index whose `dimension` is unreadable over
            # a mixed-width label, `unindexed` named both causes while
            # `derived_payload_B` named the width alone — so a reader repairs
            # the width, re-runs, and is refused again on the dimension. Same
            # round trip, one field over. Measured before the fix.
            # The single-cause texts are byte-identical: when `dim` is readable
            # — or the label has no covering index, where an index `dimension`
            # is not a cause at all — the old string is unchanged.
            # ⛔ AND `how` NAMES IT TOO (#11389 review, P2). `how` is the
            # REMEDY channel in this function (the dim-only arm says "needs the
            # index dimension to cross-check the measured width"), so a `how`
            # that names only the width sends the reader to re-probe something
            # that will not lift the refusal. The refusal and the remedy must
            # name the same causes or the field is worse than absent.
            payload_causes: list[str] = []
            dim_cause = "the index dimension unreadable"
            if covering and dim is None:
                payload_causes.append(dim_cause)
            payload_causes.append(width_reason or "stored width not probeable")
            how = ("a single width cannot stand for this label's stored vectors"
                   if width_reason else "needs a width probe")
            if covering and dim is None:
                how += f", and {dim_cause}"
            payload = {"derived_payload_B": "UNMEASURED("
                                            + " and ".join(payload_causes)
                                            + ")",
                       "how": how}
        elif not covering:
            # ⛔ #11088: THE UNINDEXED LABELS ARE THE POPULATION THIS CENSUS IS
            # FOR, and they had no byte figure at all. The payload used to be
            # derived from the covering index's `dimension`, so every label the
            # issue exists to quantify reported
            # `UNMEASURED(no VECTOR index on embedding — nothing to derive
            # from)` — while the stored WIDTH had already been probed one branch
            # above (the `#4280` cross-check needs it). The number was in hand
            # and not printed, which is exactly the `stored`-only / missing-figure
            # class this instrument exists to refuse. The width is the
            # measurement; with no index there is nothing to cross-check it
            # against, and `how` says so rather than implying it was verified.
            #
            # ⛔ The predicate is `not covering`, NOT `dim is None`: a label can
            # carry a VECTOR index on `embedding` whose `dimension` cell is
            # unreadable, and keying on `dim` put "NO covering index" in `how`
            # beside `indexed=True` and a populated `vector_indexes_on_label` —
            # the row contradicting its own field (review, P2).
            # ⛔ The SAMPLE SIZE belongs in `how`: a probe of N rows cannot
            # prove every row agrees, so a narrower minority width outside the
            # sample is not seen. Stating the sample is the difference between
            # a bounded observation and an implied exhaustive check (review
            # round 9, P2 — the figure stays, the overclaim goes).
            payload = {"derived_payload_B": stored * width * 4,
                       "how": f"stored {stored} x probed width {width} dims x 4 B "
                              f"(vecf32); NO covering index, so the width comes "
                              f"from {width_samples} sampled row(s) "
                              "chosen by the engine (the probe carries no "
                              "ORDER BY), and is not cross-checked — a narrower "
                              "minority width outside that sample would not be "
                              "seen"}
        elif dim is None:
            # A covering index EXISTS and its `dimension` is unreadable. The
            # stored width is still measured, but coverage is not provable —
            # the same posture `unindexed` takes for this row — so the byte
            # figure refuses too rather than reading as verified.
            payload = {"derived_payload_B": "UNMEASURED(a covering index exists "
                                            "but its dimension is unreadable)",
                       "how": "needs the index dimension to cross-check the "
                              "measured width"}
        elif width != dim:
            payload = {"derived_payload_B": "UNMEASURED(stored width "
                                            f"{width} != index dimension {dim})",
                       "how": "the index and the stored vectors disagree (#4280 class)"}
        else:
            payload = {"derived_payload_B": stored * dim * 4,
                       "how": f"stored {stored} x {dim} dims x 4 B (vecf32), "
                              f"probed width {width} agrees"}
        # ── #11088: WHICH entity_type values stop answering ──────────────
        # `unindexed` above is a COUNT. The surface question is a SET: removing
        # the unindexed remainder does not change "a query", it changes the
        # query for every `entity_type` the product translates onto this label.
        # ⛔ What changes is SEMANTIC RECALL, not retrieval: with the vectors
        # gone the dense leg has nothing to answer
        # (`CALL db.idx.vector.queryNodes` on an unindexed label raises today,
        # so `run_vector_query` degrades to a brute-force scan), but
        # `classify_query` turns the FTS leg on for every text query, and
        # `_FULLTEXT_INDEX_LABEL_FIELDS` declares a fulltext index on all five
        # served labels — so a lexically-matching query keeps answering, and
        # only a query that matched ONLY by meaning goes to zero rows. Measured
        # for `:Object`; §3.1 of `docs/epics/2026-11-04-5090-vector-layer/`
        # `S3-VECTOR-CENSUS.md` also records where `STORAGE-ARCHITECTURE.md`
        # §12.1b's 2026-09-24 inventory DISAGREES (`:Source` FULLTEXT `—`, a
        # reading taken before that DDL), so the answer for `document`/`source`
        # is a census on the target graph and not an assumption. (Review round
        # 1: this comment said "returns zero rows", which the measurement
        # refuted.) A label with no `entity_type`
        # at all is the worst class: stored, unindexed AND unqueryable — so it
        # is reported as affected-for-nobody, not omitted.
        ets = affected_entity_types(label)
        # ⛔ Derived from the FINAL cell values, not from the locals above: an
        # unreadable catalogue row leaves `covering` empty, so the `else:
        # unindexed = stored` branch fabricates a full "unindexed" coverage —
        # and computing `changes` from it published `True`, plus a
        # `surface_consequence` entry, for a label whose own `unindexed` cell
        # read `UNMEASURED` three lines away (review round 1, P1).
        if unreadable_here:
            changes = ("UNMEASURED(the catalogue row was unreadable, so whether "
                       "any stored vector is unindexed is not provable)")
        elif isinstance(unindexed, int) and isinstance(stored, int):
            changes = bool(unindexed > 0 and ets)
        else:
            # Neither the count nor the coverage is measured, so neither is
            # the consequence: `False` here would be a claim built on a hole.
            changes = "UNMEASURED(removal consequence needs a measured count)"
        labels[label] = {
            "stored": stored,
            # An unreadable catalogue row is NOT "this label has no index": it
            # is a row we could not read, and the column says so.
            "indexed": ("UNMEASURED(catalogue row unreadable: "
                        f"{unreadable_here[0]})" if unreadable_here
                        else bool(covering)),
            "unindexed": (
                f"UNMEASURED(catalogue row unreadable: {unreadable_here[0]}"
                # ⛔ …and the width the probe DID measure is not cancelled by
                # it (#11389 review, P2): `width_reason` is a measured fact
                # from an independent read. Same rule as the payload above.
                + (f"; {width_reason}" if width_reason else "")
                + ")" if unreadable_here else unindexed),
            "vector_indexes_on_label": found or "none",
            "index": idx or "none",
            # ⛔ EVERY index kind, not only VECTOR: §3.1's deciding datum for
            # `:Source`/`document` is whether a FULLTEXT index exists, and the
            # doc promised the run settles it (review round 7, P2).
            "indexes_on_label": (
                "UNMEASURED(catalogue row unreadable)" if unreadable_here
                else (index_kinds.get(label) or "none")),
            "payload": payload,
            "affected_entity_types": ets,
            "removal_changes_query_results": changes,
        }
    return {"graph": graph_name, "at": at, "labels": labels,
            "catalogue": "CALL db.indexes()", "population": population_source,
            "command": CENSUS_COMMAND,
            "uri_path_graph": uri_graph_name,
            "unreadable_catalogue_rows": unreadable,
            "surface_consequence": surface_consequence(labels)}


def surface_consequence(labels: dict) -> dict:
    """The MCP/SDK surface a removal would change, from the census rows.

    ⛔ This is REQUESTED, not performed (#11088 / `AGENTS.md`'s MCP-SDK surface
    rule). The dict therefore carries `requested_not_performed: True` as a
    FIELD rather than as a sentence in a document, so a consumer reading the
    machine form cannot mistake a census for an authorisation.

    Only labels whose removal would change a query are listed. A label that is
    stored, unindexed and served by NO `entity_type` is reported in its row
    (empty `affected_entity_types`) and is deliberately absent here: nothing
    queries it, so nothing changes.

    ⛔ A label whose consequence is `UNMEASURED(...)` is listed under
    `unmeasured_labels`, NEVER dropped. Dropping it would shrink
    `entity_types_whose_query_results_change` silently — the UNDER-reporting
    direction this module's own §3 calls the dangerous one, since a surface
    request whose consequence is understated is a request the owner can approve
    by mistake (review round 1, P1). It is reachable on a live engine: an
    unreadable catalogue row, and a per-label count that times out.
    """
    affected, unmeasured = [], []
    for label, row in sorted(labels.items()):
        changes = row.get("removal_changes_query_results")
        if changes is True:
            affected.append({
                "label": label,
                "entity_types": row["affected_entity_types"],
                "unindexed": row["unindexed"],
                "stored": row["stored"],
                "derived_payload_B": row["payload"]["derived_payload_B"],
            })
        elif changes is not False:
            # `True` / `False` are the only measured answers; anything else is a
            # hole, and a hole is carried, not discarded.
            unmeasured.append({
                "label": label,
                "entity_types": row["affected_entity_types"],
                "why": changes,
            })
    return {
        "requested_not_performed": True,
        "sdk_method": VECTOR_LEG_SDK_METHOD,
        "runner": VECTOR_LEG_RUNNER,
        "surface": _annotated_surface(affected, unmeasured),
        "entity_types_whose_query_results_change": sorted(
            {et for a in affected for et in a["entity_types"]}),
        "labels": affected,
        # ⛔ The under-reporting channel. `entity_types_whose_query_results_change`
        # is a MEASURED set; a reader must not take it as the whole population
        # while this is non-empty.
        "unmeasured_labels": unmeasured,
    }


def _annotated_surface(affected: list[dict], unmeasured: list[dict]) -> list[dict]:
    """`vector_leg_surface()` with each tool's ACTUAL consequence attached.

    ⛔ The entrant list and the affected list are different questions, and the
    approval request needs the second: `tortoise_issue_insight` and
    `tortoise_suggest_entry_points` reach the leg for `point` only, and `:Point`
    is the one INDEXED label — naming them as entrants without saying so would
    read as six affected tools. Each entry therefore carries
    `reaches_affected_labels`: the intersection of what it asks the leg for with
    the `entity_type` values whose results this census measured as changing, or
    `"any (the caller chooses)"` for a pass-through tool (review round 7, P1:
    the surface was under-reported; this keeps the over-report from replacing
    it).

    An UNMEASURED consequence makes the affected set a LOWER BOUND, so the field
    says that instead of understating a tool's reach: a partial set may not be
    used to clear a tool.
    """
    surface = vector_leg_surface()
    possible = {et for a in affected for et in a["entity_types"]}
    for entry in surface:
        if "tool" not in entry:
            continue
        asked = entry.get("entity_types")
        if unmeasured:
            entry["reaches_affected_labels"] = (
                "UNMEASURED(the affected set is partial — see unmeasured_labels)")
        elif not possible:
            # ⛔ NOTHING is removable on this graph, so NOTHING changes — and a
            # pass-through tool must not print "any (the caller chooses)" here,
            # which would name two tools as changing on a graph where the
            # affected set is empty (review round 9, P2: an over-report in the
            # approval artifact, contradicting this function's own promise).
            entry["reaches_affected_labels"] = []
        elif not isinstance(asked, list):
            entry["reaches_affected_labels"] = "any (the caller chooses)"
        elif any(str(t).startswith("UNKNOWN") for t in asked):
            # ⛔ An `UNKNOWN(...)` member is the reporting channel for a
            # non-literal `entity_type`; intersecting that STRING with the
            # affected types would yield `[]` and read as a measured "no
            # change" (review round 9, P2).
            entry["reaches_affected_labels"] = (
                "UNMEASURED(its SDK method's entity_type is not a literal)")
        else:
            entry["reaches_affected_labels"] = sorted(set(asked) & possible)
    return surface


def _non_vector_indexes_line(kinds: object) -> str:
    """The text-mode line for a label's indexes, or `""` when VECTOR is all it has.

    ⛔ Extracted so the FORMAT is testable: the first version built the string
    inline and put the closing paren on the whole join instead of on each
    entry, so a label carrying two non-VECTOR kinds printed
    `FULLTEXT(a, RANGE(b)` — a malformed line in the one output a reader quotes
    into an approval request, and invisible because the single-kind case (all
    the §4 transcript had) is correct (verification gate, P2).
    """
    if isinstance(kinds, str) and kinds.startswith("UNMEASURED"):
        return f"⛔ indexes: {kinds}"
    if not isinstance(kinds, dict):
        return ""
    extra = {kind: fields for kind, fields in kinds.items() if kind != "VECTOR"}
    if not extra:
        return ""
    return ("other indexes on this label: "
            + ", ".join(f"{kind}({','.join(fields)})"
                        for kind, fields in sorted(extra.items())))


def _connect(uri: str):
    """`(graph, names)` from a `docker://`/`bolt://` URI — never embedded.

    Embedded engines have no index API at all (`_record_vector_index_inventory`
    returns early on them), so a census there would measure `indexed: False`
    for every label and read as "nothing is indexed" — a false finding. This
    refuses instead. The graph NAMES come back with the handle because a
    catalogue read on a name that does not exist CREATES the graph.
    """
    from urllib.parse import urlparse

    u = urlparse(uri)
    if u.scheme in ("", "file") or not u.hostname:
        # Exit 2 = "the instrument could not measure" (the docstring's
        # contract). ⛔ A NON-INT SystemExit argument exits **1**, so the message
        # is printed and the code passed explicitly — passing the string made
        # the documented `2` a contract the code never implemented, and a
        # caller could not tell "could not measure" from "a row is NOT MET".
        print(
            "census: an embedded/absent engine has no index API — pass a "
            "docker:// or bolt:// URI (embedded would report indexed=False for "
            "every label, which is NOT the same fact)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    from falkordb import FalkorDB

    from tortoise.projection import _bounded_server_socket_kwargs

    # #8118: the read bound comes from the product's ONE resolver, never from
    # this call site. ``falkordb.FalkorDB`` defaults ``socket_timeout=None``
    # and hands it to redis-py explicitly, so an unbounded client parks a
    # "read, change nothing" census in ``recv()`` forever against a stalled
    # engine (#2969's defrag loop, #2838's MERGE lock) — alive, 0% CPU, no
    # error, which is the one outcome this instrument cannot tolerate.
    db = FalkorDB(
        host=u.hostname,
        port=u.port or 6379,
        password=u.password or "",
        **_bounded_server_socket_kwargs(),
    )
    try:
        names = list(db.list_graphs() or [])
    except Exception:
        names = None
    return db, names


# ── The report ─────────────────────────────────────────────────────────────


def measure() -> dict:
    """Run the whole instrument. Clears the gate flags first — a lane's own env
    must not be able to make a gate read as enforced or as idle.

    ⛔ Both switches are set EXPLICITLY to their OFF value (`#10996`). Popping
    them cleared the ambient value but produced an "off" reading only while the
    flags were default-OFF; `TORTOISE_VALUE_GATE` now defaults ON (the S2.2
    mechanical half, `EXTRACTOR-V4-ARCHITECTURE.md` §S2.2), so an unset value
    would have made every row of this instrument read a DIFFERENT configuration
    than the one it declares.
    """
    # Snapshot and RESTORE: an import of a "read-only" instrument must not
    # leave the rest of the caller's process with both gates disabled.
    _flags = {v: os.environ.get(v) for v in ("TORTOISE_EMBED_GATE", "TORTOISE_VALUE_GATE")}
    for var in _flags:
        os.environ[var] = "0"
    try:
        rows = _measure_rows()
    finally:
        for var, value in _flags.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
    return {
        "issue": 10465,
        "epic": 5090,
        "head": _head(),
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "rows": [asdict(r) for r in rows],
        "predicates": count_embed_predicates(),
        "seams": _write_seams_that_embed(),
    }


def _measure_rows() -> list[Row]:
    rows = [score_rule_bullet(), score_path_bullet(),
            score_fallback_bullet(), score_v1_bullet()]
    return rows


def _head() -> str:
    try:
        import subprocess

        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True,
            text=True, check=False,
        ).stdout.strip() or "UNMEASURED(git rev-parse returned nothing)"
    except Exception as e:
        return f"UNMEASURED({type(e).__name__}: {e})"


def _cell(value: str) -> str:
    """One GFM table cell: a literal `|` is written `\\|` (GFM §4.10, Ex. 200).

    The escaping belongs to the EMITTER, not to each note. Three of the four
    rows carry text this tool does not author — `shipped["files"]` config lines,
    and `V1_SURFACES` doc lines, one of which is a markdown document whose V1
    discussion lives in *table rows*. A per-note rule has to be remembered by
    every `notes` producer, so it is only ever as wide as the last person to
    remember it; escaping here covers a row added tomorrow.
    """
    return str(value).replace("|", "\\|")


def _table(rows: list[Row]) -> str:
    out = ["| # | bullet | verdict | evidence |", "|---|---|---|---|"]
    for r in rows:
        out.append(
            f"| {r.bullet} | {_cell(r.text)} | **{r.verdict}** | {_cell(r.observed)} |")
    # The command is NOT decoration: `#10465` scores a bullet WITH its command,
    # so a row printed without one would be unscored evidence in the one place
    # a reader actually looks.
    out.append("")
    for r in rows:
        out.append(f"- row {r.bullet} command: `{r.command}`")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="machine-readable report")
    ap.add_argument("--census", action="store_true",
                    help="also take the per-label vector census")
    ap.add_argument("--uri", default=os.environ.get("TORTOISE_DB_URI", ""),
                    help="a docker:// or bolt:// URI (default $TORTOISE_DB_URI)")
    ap.add_argument("--graph", default=os.environ.get("TORTOISE_GRAPH_NAME", ""),
                    help="the graph NAME to census (default $TORTOISE_GRAPH_NAME)")
    args = ap.parse_args(argv)

    try:
        report = measure()
    except ImportError as e:
        # The other route to the documented `2`: a gate module the instrument
        # SCORES that will not import. Without this the traceback exits 1, which
        # is indistinguishable from a verdict failure.
        print(f"could not measure: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    unmeasured = False
    if args.census:
        if not args.uri:
            report["census"] = {"error": "UNMEASURED(no --uri and no TORTOISE_DB_URI)"}
            unmeasured = True
        else:
            # ⛔ The graph NAME comes from the URI's PATH, parsed the way
            # `_connect` parses it — never from the last `/`-segment of the raw
            # URI. For `docker://:SECRET@host:6379` the path is EMPTY and that
            # segment is `:SECRET@host:6379`, i.e. the URI's USERINFO: the old
            # derivation carried the password into `report["census"]["graph"]`
            # (and, on the text path, into a line printed twice), reachable with
            # NO FLAG AT ALL because `--uri` defaults to `$TORTOISE_DB_URI`.
            # Same credential class as `tests/_embedded.py`'s warning and #3039
            # (review round 13, P2). A path-less URI names NO graph, so the
            # census cannot be taken — which is stated, never substituted with
            # the authority.
            from urllib.parse import urlsplit

            uri_path_name = urlsplit(args.uri).path.strip("/").rsplit("/", 1)[-1]
            graph_name = args.graph or uri_path_name
            if not graph_name:
                report["census"] = {
                    "error": "UNMEASURED(no graph name: the URI path names "
                             "none and --graph is absent — a URI's authority "
                             "is not a graph name)"}
                unmeasured = True
            else:
                db, names = _connect(args.uri)
                # ⛔ The handle is selected by the NAME the report will carry.
                # Using the URI path while LABELLING the row `--graph`
                # attributes one graph's numbers to another (this tool's own
                # review, P1: it printed `Point stored=0` for a graph holding
                # 50 vectors). `uri_path_name` is recorded so a reader can see
                # both — and `None`, not `''`, when the URI carries no path.
                graph = db.select_graph(graph_name)
                report["census"] = vector_census(
                    graph, graph_name, graph_names=names,
                    uri_graph_name=uri_path_name or None)
                census = report["census"]
                unmeasured = unmeasured or str(
                    census.get("catalogue", "")).startswith(
                        "UNMEASURED") or "error" in census

    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 2 if unmeasured else 0

    print(f"#10465 — #5090 DoD, measured at {report['head']} on {report['at']}\n")
    print(_table([Row(**{k: v for k, v in r.items()}) for r in report["rows"]]))
    p = report["predicates"]
    print(f"\n§12.2a predicates: {p['count']} (target {p['target']}) — "
          f"{p['verdict']}; owners={p['owners']}; shared identity="
          f"{p['rule_set_is_shared_identity']}")
    if p["unparseable"]:
        # ⛔ Printed BESIDE the count, so `<N> — MET` can never be read off a
        # line whose population had a hole in it (`UNDETERMINED` is above).
        print(f"  ⛔ unreadable modules (this count could not scan them): "
              f"{p['unparseable']}")
    if "census" in report:
        c = report["census"]
        if "error" not in c:
            print(f"\nCensus — graph `{c.get('graph')}` at {c.get('at')} "
                  f"({c.get('catalogue', '')}):")
            # A figure quoted into an epic body must carry the way it was
            # produced (`#10465` target 1) — the docstring says so, and the text
            # path was the one place that did not.
            print(f"  command: {c.get('command', CENSUS_COMMAND)}")
        for label, d in (c.get("labels") or {}).items():
            print(f"  {label:10s} stored={d['stored']!s:12s} "
                  f"indexed={d['indexed']!s:6s} unindexed={d['unindexed']!s:12s} "
                  f"payload={d['payload']['derived_payload_B']}")
            # #11088: the count is not the consequence — the SET of
            # `entity_type` values is. Printed on the row it belongs to, so a
            # reader cannot lift the number without reading what removing it
            # would change.
            # ⛔ `removal of the UNINDEXED remainder`, not `removal`: the field
            # is about the unindexed share, and on an INDEXED label (`:Point`,
            # the only one) the bare sentence read "removal changes query
            # results: False" — one paraphrase from "deleting every Point's
            # embedding is harmless" (review round 1, P2).
            print(f"  {'':10s} entity_type(s) served by this label: "
                  f"{d.get('affected_entity_types') or 'none (no query path)'}"
                  f" — removing the UNINDEXED remainder changes query results: "
                  f"{d.get('removal_changes_query_results')}")
            # ⛔ §3.1 leans on a FULLTEXT index to say a lexically-matching
            # query survives a vector removal, and said "the same run settles
            # it" while the run reported VECTOR rows only. The kinds are now
            # read, so they are PRINTED — a datum a reader must open the JSON
            # for is a datum the text mode's claim cannot stand on (review
            # round 7, P2).
            indexes = _non_vector_indexes_line(d.get("indexes_on_label"))
            if indexes:
                print(f"  {'':10s} {indexes}")
        sc = c.get("surface_consequence")
        if sc:
            print("  surface consequence — removal is REQUESTED, not "
                  "performed; it needs the owner's approval (MCP/SDK surface):")
            print(f"    affected entity_type values: "
                  f"{sc.get('entity_types_whose_query_results_change') or 'none'}")
            # ⛔ An UNMEASURED surface is PRINTED, not skipped — dropping it left
            # the `path:` line starting with a bare `/` and understated the
            # surface (review round 1, P3).
            for entry in sc.get("surface") or []:
                if "tool" not in entry:
                    print(f"    ⛔ surface: {entry.get('tools')}")

            def _surface_entry(entry: dict) -> str:
                # ⛔ A tool whose SDK method names the type itself carries the
                # TYPE, not a pass-through arrow: printing both classes the same
                # way would hide the one the caller never chooses (review round
                # 7, P1).
                fixed = entry.get("entity_types")
                chosen = ("" if not isinstance(fixed, list)
                          else ", entity_type=" + "|".join(fixed))
                return f"{entry['tool']} ({entry['rest']}{chosen})"

            path = " / ".join(_surface_entry(t) for t in sc.get("surface") or []
                              if "tool" in t)
            print(f"    path: {path}"
                  f" → {sc.get('sdk_method')}(entity_type=…) → {sc.get('runner')}")
            # The question the approval request actually asks: WHICH tools'
            # results change. Derived, per tool, from the measured set.
            changed = [t for t in sc.get("surface") or []
                       if "tool" in t and t.get("reaches_affected_labels")]
            if changed:
                print("    tools whose results change: " + " / ".join(
                    f"{t['tool']} ({t['reaches_affected_labels']})"
                    for t in changed))
            for entry in sc.get("unmeasured_labels") or []:
                print(f"    ⛔ UNMEASURED — {entry['label']} "
                      f"({entry['entity_types'] or 'no entity_type'}): {entry['why']}")
                print("       the affected set above is MEASURED ONLY; it is not "
                      "the whole population")
        if "error" in c:
            print(f"  {c['error']}")
        if c.get("population"):
            print(f"  population: {c['population']}")
        if c.get("unreadable_catalogue_rows"):
            # ⛔ The rows are `(label-or-None, why)` TUPLES (the per-label filter
            # unpacks them), so joining them as strings raised `TypeError` and
            # sent the whole run to `UNMEASURED(...)` with exit 2 — for a
            # census that measured fine. The `--json` path hid it (`default=str`).
            print("  unreadable catalogue rows: " + "; ".join(
                f"{lab}: {why}" if lab is not None else why
                for lab, why in c["unreadable_catalogue_rows"][:3]))
    return 2 if unmeasured else 0


def cli(argv: list[str] | None = None) -> int:
    """`main`, with the documented exit contract enforced for every route.

    The docstring promises `2` when the instrument could not measure. A raised
    `ImportError`, a row scorer that throws, or an unreachable engine must all
    land there — not on `1` with a traceback, which a caller cannot tell from a
    red row.
    """
    try:
        return main(argv)
    except SystemExit as e:  # `_connect` refuses an embedded engine this way
        if e.code in (0, None):
            return 0
        # `SystemExit("msg")` carries a STRING code — `int()` on it raised
        # out of this very handler and exited 1 (review round 5, P3).
        return e.code if isinstance(e.code, int) else 2
    except Exception as e:
        print(f"dod-5090-probe: UNMEASURED({type(e).__name__}: {e})",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
