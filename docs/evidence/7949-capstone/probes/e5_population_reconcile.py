#!/usr/bin/env python3
"""#10990 (C9) — E5's 25-vs-29 population question, answered mechanically.

⚠️ **ARCHIVAL (#15731) — this probe no longer RUNS.** It imported
``tools.capstone_preregistration_check`` (``parse_pins`` / ``derive_corpus_facts``), which
was deleted with the ``#7949``/``#9075`` pin suite under the ``#14948`` ruling. The numbers
it produced are the committed evidence; re-deriving them means porting those two calls into
a fresh helper — ``parse_pins`` survives in ``tools/s3_prior_ablation.py``, and
``derive_corpus_facts`` survives nowhere. The pin file that exercised this probe,
``tests/test_7949_e5_population_reconcile.py``, went with the same suite.

There is no runnable body left. ``reconcile()`` refuses with that message before it reads
or imports anything, and no flag is parsed: a half-live probe that printed a report from an
archived import would be worse than one that says it is archived.

E5's registered denominator is the **29 marker-bearing sentences** of the frozen corpus
(`preregistration.json.criteria[E5].denominator`), and the row's own note says the two
populations ``must be reconciled before either number is called final``. The *canonical-count* ruling is carried by
`#5087` (`#9738`, which owned it until 2026-11-02, closed on its own section-10 record correction
— not on a measurement of this number); this probe answered the narrower, mechanical half that a
lane may answer without one:

    are the 29 and the 25 the same population counted twice?

**The answer is no, and it is not a rounding difference.** They are two instruments over two
different vocabularies and two different units:

* ``29`` = **sentences** in the corpus fixture that match the pre-registration's own
  ``hedge_scope_lexemes`` (24 terms, `PRE-REGISTRATION.md` pins block; 343 sentences total).
  Derived by the (now deleted) checker itself — ``capstone_preregistration_check.derive_corpus_facts``.
* ``25`` = **planted qualifiers** in the sealed gold (``gold/<session>.gold.json
  -> planted_qualifiers``), which is what the registered scorer (`score_qualifiers.py`)
  classifies.

They diverge in **both directions across sessions** — markers exceed qualifiers in three
sessions (wp01, wp02, wp04) and fall short in two (wp03, wp05), agreeing in the remaining
two — which is what makes a count-for-count reconciliation impossible rather than merely
unfinished. No monotone map between them exists:

* ``wp01_quarry_debug`` carries **8** marker sentences and **3** planted qualifiers.
* ``wp05_retro_writeup`` carries **0** marker sentences and **3** planted qualifiers — the
  decisive case (below). Its qualifiers (``about``, ``they are both good``, ``that was the decision
  after the August incident``) are in the fixture text but none of their words is in the
  corpus lexeme table, and the corpus table's terms (``probably``, ``roughly``,
  ``at least`` …) are not what the gold planted there.

So the registered "29 marker-bearing sentences" is **not a scoring population**: no gold binds
any of its 29 sentences to a qualifier, and the only population that carries a gold is the 25.
This made E5's red on the raw floor a verdict on *that* population (which is what the row
already reports) and left the choice between 29-as-denominator and 25-as-denominator to the
reconciliation `#5087` carries — narrowed, not decided, by this file.

The run that produced those numbers was::

    uv run python docs/evidence/7949-capstone/probes/e5_population_reconcile.py [--json]

Both spellings now refuse (``rc=1``, the message below, no traceback) — there is no live
re-derivation in this file, and none is advertised.
"""
from __future__ import annotations

_ARCHIVED = (
    "ARCHIVED (#15731): this probe reads `tools.capstone_preregistration_check` — "
    "`parse_pins` / `derive_corpus_facts` — which was DELETED with the #7949/#9075 pin "
    "suite under the #14948 ruling. The numbers it produced are the committed evidence "
    "(README §E5, `e5-rescore.json`, `preregistration.json`); re-deriving them means "
    "porting `parse_pins` from `tools/s3_prior_ablation.py` plus `derive_corpus_facts`, "
    "which survives nowhere. Nothing re-checks this bundle any more."
)


def reconcile() -> dict:
    """The per-session table plus the two-vocabulary evidence — ARCHIVED, so it refuses.

    The body that built the table is gone with the two calls it needed; what it measured
    is recorded in `README.md` §E5 and `e5-rescore.json`, and the explanation at the top
    of this file is what a re-derivation would have to reproduce.
    """
    raise SystemExit(_ARCHIVED)


def main() -> None:
    """Entry point — archived, so it refuses before an argument can look like a live run."""
    reconcile()


if __name__ == "__main__":
    main()
