"""Where the TEXT index lives — the graph's ``db.idx.fulltext``, or the record (#15597).

WHY THIS MODULE IS THE PLACEMENT DECISION'S ONE HOME
====================================================
The owner's decision (2026-12-07, `#15597`), verbatim: *"most likely text search
needs to move to postgres … generally we only want to do in FalkorDB what
justifies paying for FalkorDB (postgres is way way cheaper)."* The measurement
that gates it is `docs/research/2026-12-08-13103-postgres-tokeniser/`: on the
same corpus, with the SAME tokeniser on both sides, the Postgres leg scores
**0.9500 recall@3** against the graph leg's **0.9633** — **−1.33 points,
p = 0.557**, i.e. not distinguishable from zero on the surface that run models,
and the whole 25-point gap everyone remembered was TOKENISATION, never the store.

The other half of the decision is why it is not merely a cost win: the fulltext
index is what makes a graph-key bulk restore block the whole FalkorDB INSTANCE —
measured **0.32 s at 20 k nodes → 1.57 s at 90 k**, with a bystander's worst
`PING` tracking the restore (`docs/evidence/12766-fulltext-restore/`). FalkorDB
runs one command at a time, so that pause is felt by every tenant sharing the
instance. Dropping the index costs **0.03 s / 41 ms** at the same sizes.

⚠️ **This module is the SWITCH, not the migration.** It decides whether a store
builds (and keeps) the graph's fulltext index. `tortoise/record_lexical.py` is
the surface that answers text reads from Postgres; `tortoise/search_engine`
routes to it first. Nothing here reads or writes a row.

THE DEFAULT, AND WHY IT IS NOT A FLAG
=====================================
A graph whose TEXT READER is armed answers text search from the record, so it
has no reason to pay for an index it will not use — and every restore it runs
would rebuild it. A graph with **no reader** (the embedded FalkorDBLite lane, a
self-hosted graph with no Postgres, or a record whose text leg was not armed)
has nowhere else to answer from, so it keeps the index. That is the whole rule:

    the graph keeps the text index iff no reader will answer text search,
    unless an operator states otherwise with ``TORTOISE_GRAPH_FULLTEXT_INDEX``.

⛔ THE PREDICATE IS THE READ'S OWN (``record_lexical.armed()``), NOT "a DSN is
configured". Those are different conditions and using the DSN alone was a
silent capability loss: a record with `TORTOISE_RECORD_TEXT_LEG` unset answers
NOTHING on the text leg, so a store that retired its graph index on the
strength of the DSN alone would answer "no such index" to every text search on
all five labels — and the retirement is one-shot, so recovery needs an operator
who knows to set a pin. One predicate, one home: the placement asks whether a
reader exists, and the read asks the same question of the same function.

⛔ It is deliberately NOT "always off". Defaulting the index off everywhere would
silently remove text search from every deployment without a record — a capability
loss dressed as a cost win. The rule is about where the answer can come from,
not about which store is fashionable.

THE ESCAPE HATCH IS FOR MEASUREMENT, NOT FOR HEDGING
====================================================
``TORTOISE_GRAPH_FULLTEXT_INDEX=1`` builds and keeps the graph index even when a
record is armed. It exists so the two surfaces can be measured against each other
on one box (the per-label parity harness) and so an operator can pin the old
behaviour while a migration is verified. It is read at call time, never cached,
because the measurement flips it inside one process.
"""
from __future__ import annotations

import logging
import os

from .env_truthy import is_truthy

LOG_NAME = "tortoise.graph_text_index"

#: The explicit override. Unset ⇒ the adaptive default below. ``1`` forces the
#: graph index ON, ``0`` forces it OFF, on every deployment.
ENV = "TORTOISE_GRAPH_FULLTEXT_INDEX"

#: The Meta marker recording that this store's graph fulltext indexes were
#: retired. One row, written once per graph, so a later boot does not re-drop —
#: and RE-VALIDATED against the store, because an unarmed boot rebuilds them.
RETIRED_MARKER_KEY = "graph_fts_retired_15597"

#: The Meta marker recording that this store's retirement pass found NO drop form
#: the engine would accept. `retired` would be a lie about a store that still
#: carries the index, and having no mark at all would re-issue five failing drops
#: (and a WARNING) on every setup — this function is reached from the hosted
#: per-request path. An operator clears it after an engine upgrade; the WARNING
#: that mints it says so.
REFUSED_MARKER_KEY = "graph_fts_retire_refused_15597"


def record_armed() -> bool:
    """Can the record answer a text read on this deployment?

    ⛔ THE READ'S OWN PREDICATE, DELEGATED — never re-derived here. The read
    asks ``record_lexical.armed()`` (the arming flag AND a resolvable DSN), so
    the placement asks the same function: two spellings of one condition is how
    a store came to retire its graph index while the read declined to ask the
    record at all (the #15597 review P0).

    ⛔ A malformed DSN raises inside ``record_lexical.armed`` (a configured but
    unusable record is a misconfiguration, not an armed reader). That is a READ
    failure, not a placement verdict, so it answers ``False`` here: the graph
    keeps its index, which is the branch that can still answer search.
    """
    try:
        from .record_lexical import armed

        return armed()
    except Exception:  # noqa: BLE001, RUF100 — no usable reader ⇒ keep the index
        return False


def enabled() -> bool:
    """Does this store build and keep the graph's ``db.idx.fulltext`` indexes?"""
    raw = os.environ.get(ENV)
    if raw is not None and raw.strip():
        return is_truthy(raw)
    return not record_armed()


def describe() -> str:
    """One line for the operator log — which surface won, and why."""
    raw = os.environ.get(ENV)
    if raw is not None and raw.strip():
        return (f"graph fulltext index {'ENABLED' if is_truthy(raw) else 'DISABLED'}"
                f" — pinned by {ENV}={raw}")
    if record_armed():
        return ("graph fulltext index DISABLED — the record's text leg is armed, "
                "so text search answers from Postgres and a restore rebuilds "
                "nothing (#15597)")
    return ("graph fulltext index ENABLED — no record text reader is armed, so "
            "the graph is the store that answers text search")


def log_placement() -> None:
    logging.getLogger(LOG_NAME).info("%s", describe())
