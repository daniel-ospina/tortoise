"""A frozen ``graph-scripts/`` one-shot must carry a DECLARED provenance marker
(#4830).

WHY THIS FILE EXISTS
--------------------
``graph-scripts/`` records "this script is a historical one-shot, do not run it"
in **four mutually independent spellings** across **24 files**:

==================================================  =====  ==========================
spelling                                             files  where
==================================================  =====  ==========================
``# Historical — uses embedded tortoise.db. …``         20  line 2
``HISTORICAL ONE-SHOT — queries the removed …``          2  module docstring, line 4
``# ARCHIVED (2026-08-05) — superseded by …``            1  line 2
``⚠️ SUPERSEDED — THE OPTION SET BELOW IS …``            1  module docstring, line 1
==================================================  =====  ==========================

Nothing reconciled them, and **no test asserted one exists** — so nothing could
ask "does every frozen one-shot carry a marker?", because "a marker" was four
different strings. A marker is not a mechanism; this module is the mechanism.

WHAT IT DECLARES (the contract)
-------------------------------
``MARKER_SPELLINGS``
    The accepted provenance spellings, **declared here and nowhere else**, as
    they appear in the files. ``declared_spelling()`` normalises (leading
    ``#``/``>``/quote decoration is not part of the spelling) and answers
    whether a header line is one of them.
``UNMARKED_SCRIPTS``
    The declared residue: tracked ``graph-scripts/`` files that carry **no**
    marker today. This is the *retrofit's remaining scope*, named so it is
    visible and countable, and a file that is neither marked nor listed here
    REDS. The list can therefore only SHRINK as the retrofit lands — a ratchet,
    not a skip.
``PRICE_BEARING_SCRIPTS``
    The declared set of scripts that assert a **price of this product**; each
    must carry a marker AND name ``CANONICAL_PRICE_SOURCE``.
``CANONICAL_PRICE_SOURCE``
    ``product/pricing.json`` — the file ``tortoise/pricing.py`` names canonical
    (``"status": "current"``, ``"owner_confirmed": "2026-08-07"``).

FAIL-CLOSED — AN UNRECOGNISED SPELLING IS REJECTED, NOT COUNTED
--------------------------------------------------------------
``MARKER_CANDIDATE_RE`` is deliberately **broader** than the declared set: any
header line that *opens* with a provenance stem (``HISTORICAL``, ``ARCHIVED``,
``SUPERSEDED``, ``DEPRECATED``, ``FROZEN``, ``OBSOLETE``, after comment/quote
decoration and an optional ⚠️/🚨) is a candidate. A candidate that matches no
declared spelling is reported as ``unmatched`` and reds the check. That is what
stops a FIFTH spelling of that shape from being silently counted.

The search region is the module **header** — leading comments plus the module
docstring, up to the first real statement — because that is where a provenance
marker belongs. Scanning the whole file instead flagged two body identifiers
(``superseded = […]`` in ``audit_graph.py`` / ``audit_graph_deep.py``) as
markers, which is exactly the noise that trains a guard away.

DECLARED BOUNDS — WHAT THE FAIL-CLOSED RULE DOES *NOT* CATCH
-----------------------------------------------------------
Stated here rather than left for a reader to discover, because each one is a
route by which the declaration could be incomplete:

* a marker whose text opens on **no** stem (``# This script is obsolete``). A
  stem-ANYWHERE rule would catch it and was measured against the corpus — it
  false-positives on ordinary prose (``2500_backfill_terminal_ep_vacuity.py``'s
  "This one-shot sweep aligns those existing rows…"), and a rule that reds on
  prose gets trained away. This is the blind spot #4830 item 2 exists to close;
  parsing prose is what a machine-readable field removes.
* a marker placed **outside the header** (after the first statement).
* a **second annotation** on an already-marked file that opens on no stem —
  e.g. ``# NOTE: this script is FROZEN, do not run``. The file is already
  counted as marked, so the extra line is neither declared nor refused.

Each bound is a limit on the DECLARATION's completeness, not a licence: a marker
of any shape that is found is still refused unless it is declared.

WHAT IS DELIBERATELY *NOT* HERE
-------------------------------
* **No normalisation of the 24 files.** Unifying the spellings is the issue's
  own separate (expensive) sweep; this module declares the contract the sweep
  will normalise *towards*, without doing the churn.
* **No machine-readable provenance field** (``frozen | superseded | archived``
  + ``canonical_source``) per script, also proposed by #4830. The two
  assertions above do not need it, and adding it is a 24-file data migration —
  deferred with the retrofit. The lexical price trigger below is the proxy that
  item 2 would replace.

Exit codes
----------
    0  the declared contract holds
    1  at least one violation — every one is printed, never summarised away
    2  usage or environment error (``graph-scripts/`` missing)

The tool has exactly one job (check the contract), so the check always runs;
there is no opt-in flag whose absence would silently skip it.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import would fail first, with an unattributed error.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/graph_script_provenance.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/graph_script_provenance.py`"
    )

import argparse
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

REPO_ROOT = Path(__file__).resolve().parent.parent
GRAPH_SCRIPTS = REPO_ROOT / "graph-scripts"

#: The canonical price source: named canonical by ``tortoise/pricing.py``
#: (``"status": "current"``, ``"owner_confirmed": "2026-08-07"``).
CANONICAL_PRICE_SOURCE = "product/pricing.json"

#: THE contract (#4830). One declaration, consumed by the test that checks it.
#: Spelled exactly as the files carry them; comparison is decoration-insensitive
#: (see ``_normalise``), so the leading ``#``/``"""`` is not part of the identity.
MARKER_SPELLINGS: tuple[str, ...] = (
    "# Historical — uses embedded tortoise.db. Do not run against production Docker.",
    "HISTORICAL ONE-SHOT — queries the removed context field (see #49);",
    "# ARCHIVED (2026-08-05) — superseded by the generic `tortoise decide` command.",
    '"""⚠️ SUPERSEDED — THE OPTION SET BELOW IS NOT OUR PRICE LIST. Do not use this to file pricing.',
)

#: Declared markerless residue — the retrofit's remaining scope. Measured at
#: #4830 as 24 marked + 33 unmarked = the 57 tracked ``graph-scripts/*.py``;
#: #1338's ``dream-scale-bench.py`` added one markerless script (58 tracked).
#: NOT a claim that these are live drivers: it says only that they carry no
#: marker TODAY. A new script must pick a side: mark it, or add it here — and
#: adding it is bounded by ``UNMARKED_CEILING`` below, so the residue cannot grow
#: quietly and the retrofit's progress shows up as a shrinking count.
UNMARKED_SCRIPTS: frozenset[str] = frozenset(
    {
        # Live rollout for graphs with pre-v3.47 edge messages.
        "16545_rollout_v347_ep_messages.py",
        "1714_dedup_observation.py",
        # #4125: the LIVE operator CLI for the pre-#4005 basename session-Source
        # migration. It is deliberately NOT marked: every declared spelling
        # (HISTORICAL/ARCHIVED/SUPERSEDED/DEPRECATED/FROZEN/OBSOLETE) asserts
        # the script does not run, while this one is the migration the
        # durability doc tells an operator to run on an unmigrated graph. So it
        # takes the residue side, and the ceiling moves with it (below).
        "4125_migrate_legacy_session_sources.py",
        # #11070: the LIVE operator path for the pre-#10852 session-Source prose
        # repair. Same side, same reason as #4125's CLI above — every declared
        # spelling asserts the script does not run, while this one is the
        # runbook's census/repair/verify command against a live graph. Marking it
        # would be a false provenance statement, so it takes the residue side and
        # the ceiling moves with it (below).
        "11070_repair_session_source_prose.py",
        # #13880: the LIVE door that files the business map (see JUDGEMENT.md in
        # that directory). Same side, same reason as #4125's CLI and #11070's
        # runbook command above — every declared spelling asserts the script does
        # not run, and this one is meant to be run. Keyed by its path RELATIVE to
        # `graph-scripts/`, because it is the corpus's first nested script.
        "business_map_13880/file_map.py",
        "2146_e2e_live_orphan_cleanup.py",
        "2146_falkordb_graph_cleanup.py",
        "2199_baseline_source_rename.py",
        "2500_backfill_terminal_ep_vacuity.py",
        "4220_blog_residue_cleanup.py",
        "a3_pilot.py",
        "audit_beta_gate.py",
        "audit_ids.py",
        "backfill_embeddings.py",
        "backfill_invite_ghost_members.py",
        "backfill_is_episodic.py",
        "backfill_is_operator.py",
        "backfill_onboarding_state.py",
        "backfill_pack_installs.py",
        "backfill_references.py",
        "baseline_scan.py",
        "clear_max_sessions_4010.py",
        "connectivity_gate.py",
        "context_removal_audit.py",
        "decide.py",
        "dream-scale-bench.py",
        "e2e_live_reconcile.py",
        "graph-diagnostics.py",
        "merge_endometriosis.py",
        "migrate_direction.py",
        "migrate_instantiates_to_about.py",
        "parity_sample.py",
        "pre_migration_snapshot.py",
        "profile_395_local_ep.py",
        "rdb_snapshot_restore.py",
        "remove_context_migration.py",
        "repair_false_onboarding_completion.py",
        "smoke_test.py",
    }
)

#: The ratchet: the markerless residue may never GROW. Raised only deliberately,
#: in its own diff — and lowered by the retrofit as it marks files, so the count
#: is a progress reading, not a fact that re-stales silently.
#: 34 -> 35 (#4125): `4125_migrate_legacy_session_sources.py` is a LIVE operator
#: CLI and cannot truthfully take a "does not run" marker — the deliberate,
#: argued raise the ratchet reserves for the diff that adds such a script.
#: 35 -> 36 (#11070): `11070_repair_session_source_prose.py` is the same shape —
#: a live operator path, not a historical artefact — so it is declared residue
#: rather than mislabelled, and the ratchet is raised in the diff that adds it.
#: 36 -> 37 (#13880): `business_map_13880/file_map.py` is the LIVE door that files
#: the business map through the MCP tools — the same shape as #4125/#11070, and
#: for the same reason: every declared spelling asserts the script does not run,
#: while this one is told to run. It is also the corpus's first NESTED script,
#: which is why `scan()` now recurses (a nested script the flat glob cannot see
#: escaped this contract entirely — measured on #13880's review).
#: 37 -> 38 (#16545): the EP rollout is an active migration, like #4125.
UNMARKED_CEILING = 38

#: Scripts that assert a price **of this product**. #4830's sharpest gap: both
#: ``bp_approach_cycle3``/``cycle4`` assert non-canonical tiers as ours and
#: already carry a marker that says nothing about pricing — stale-as-ours with a
#: marker on it, and nothing red. ``bp_approach_cycle1`` asserts the same
#: superseded ``$20/month`` / ``$100`` boundaries, so it is in the set too: the
#: trigger fires on the tier vocabulary (``freemium``/``premium``) that all three
#: share, and no lexical rule separates cycle1 from the two the issue names.
#: Narrowing the set to those two would therefore leave cycle1's explicit
#: boundary unguarded — the hole this assertion exists to close. The check also
#: asserts this set EQUALS the lexically detected one, so a new price-bearing
#: script cannot be silently omitted.
PRICE_BEARING_SCRIPTS: frozenset[str] = frozenset(
    {
        "bp_approach_cycle1.py",
        "bp_approach_cycle3.py",
        "bp_approach_cycle4.py",
    }
)

_PROVENANCE_STEM = r"(?:HISTORICAL|ARCHIVED|SUPERSEDED|DEPRECATED|FROZEN|OBSOLETE)"

#: A Python string-prefix + triple-quote docstring opener, anchored at the line
#: start. The prefix (`r`, `b`, `rb`, …) MUST be part of the opener: matching only
#: bare triple quotes missed an ``r"""`` module docstring entirely, so a marker
#: inside it was neither counted nor refused (a fail-OPEN hole).
_DOCSTRING_OPEN_RE = re.compile(r'^[rRuUbBfF]{0,2}("""|\'\'\')')


def _closes_docstring(remainder: str, quote: str) -> bool:
    """True when *remainder* CLOSES a docstring opened with *quote*.

    The token must be at the END (optionally followed by a comment), not merely
    present: the triple-quote token occurring inside the docstring's own text —
    the #4731 spelling literally embeds one — would otherwise close it early and
    re-open a phantom docstring over the rest of the header.
    """
    return re.search(re.escape(quote) + r"\s*(?:#.*)?$", remainder) is not None

#: A header line that CLAIMS provenance — deliberately broader than the declared
#: set, so an unrecognised spelling is FOUND and then rejected (fail-closed).
#: Leading comment/quote decoration and an optional ⚠️/🚨 are not part of the
#: claim. Anchored to the line start, so body identifiers named ``superseded``
#: never match.
MARKER_CANDIDATE_RE = re.compile(
    rf"^[\s#>'\"]*(?:\U0001f6a8|\u26a0\ufe0f|\u26a0)?\s*{_PROVENANCE_STEM}\b",
    re.IGNORECASE,
)

#: The lexical price trigger: a currency amount and a product tier or first-person
#: attribution on the SAME line. A proxy for "asserts a price of this product" —
#: it deliberately does not fire on third-party costs (``Neo4j $65/mo``) that name
#: no tier of ours. #4830 item 2 (a machine-readable field) is what removes the
#: need to parse prose; deferred with the retrofit.
PRICE_LINE_RE = re.compile(r"(?i)^(?=.*\$\d)(?=.*\b(?:freemium|premium|our|ours)\b)")

def _normalise(line: str) -> str:
    """The spelling, stripped of comment/quote decoration — not of its words."""
    stripped = line.strip()
    return re.sub(r"^[#>'\"]+", "", stripped).strip()


def header_lines(source: str) -> list[tuple[int, str]]:
    """``(lineno, line)`` for the module header: leading comments + the module
    docstring, up to the first real statement.

    A provenance marker belongs in the header; scoping to it is what lets
    ``MARKER_CANDIDATE_RE`` be broad without flagging body identifiers. Written
    as a text state machine rather than ``ast`` so a corpus file that does not
    compile under this interpreter cannot break the guard.
    """
    out: list[tuple[int, str]] = []
    doc_quote = ""
    for lineno, line in enumerate(source.splitlines(), 1):
        stripped = line.strip()
        if doc_quote:
            out.append((lineno, line))
            # The CLOSE is the token at the END of the line (optionally followed
            # by a comment), not ``endswith``: a trailing comment after the
            # closing quotes (`"""Doc."""  # note`) otherwise kept the docstring
            # open and swallowed the rest of the header into the marker region
            # (a false FAIL on a valid file).
            if _closes_docstring(stripped, doc_quote):
                doc_quote = ""
            continue
        if not stripped or stripped.startswith("#"):
            out.append((lineno, line))
            continue
        opener = _DOCSTRING_OPEN_RE.match(stripped)
        if opener:
            out.append((lineno, line))
            quote = opener.group(1)
            if not _closes_docstring(stripped[opener.end():], quote):
                doc_quote = quote
            continue
        break
    return out


def declared_spelling(
    line: str, spellings: tuple[str, ...] = MARKER_SPELLINGS
) -> str | None:
    """The declared spelling this header line carries, or ``None``.

    ``None`` is a REJECTION, never a pass: it is how an unrecognised spelling is
    refused rather than counted.

    ``spellings`` defaults to THE declaration (``MARKER_SPELLINGS``) and exists
    so a test can drive the refusal with a smaller set — otherwise the only way
    to prove rejection works is to edit the contract by hand, which is the
    vacuity this guard exists to avoid.
    """
    normalised = _normalise(line)
    for raw in spellings:
        declared = _normalise(raw)
        if declared and normalised.startswith(declared):
            return raw
    return None


def names_a_price(source: str) -> bool:
    """True when the source asserts a price of this product (lexical proxy)."""
    return any(PRICE_LINE_RE.match(line) for line in source.splitlines())


def names_canonical_source(source: str) -> bool:
    """True when the CANONICAL SOURCE is named in the header (the marker block),
    not merely mentioned somewhere in the body."""
    return any(
        CANONICAL_PRICE_SOURCE in line for _, line in header_lines(source)
    )


@dataclass(frozen=True)
class Scan:
    """Raw facts about a ``graph-scripts/`` directory — no declarations applied.

    ``marked`` is a read-only mapping so ``frozen=True`` states a property the
    record actually has (a mutable ``dict`` field gave a frozen dataclass whose
    contents could still be edited and whose generated ``__hash__`` raised).
    """

    corpus: tuple[str, ...]
    #: filename -> the declared spelling it carries
    marked: Mapping[str, str]
    #: (file, lineno, text) for a candidate marker matching NO declared spelling
    unmatched: tuple[tuple[str, int, str], ...]

    @property
    def unmarked(self) -> tuple[str, ...]:
        return tuple(f for f in self.corpus if f not in self.marked)


def scan(
    root: Path = GRAPH_SCRIPTS, spellings: tuple[str, ...] = MARKER_SPELLINGS
) -> Scan:
    """Read every ``*.py`` under *root* and report its marker state.

    ⛔ RECURSIVE, keyed by the path RELATIVE to *root*: the contract is "every
    tracked script", and a flat ``glob`` silently omitted the first nested
    script that arrived (``graph-scripts/business_map_13880/file_map.py``,
    #13880) — the gate reported clean over a file it had never read. A corpus
    that can grow invisibly is the fail-open, not a missing filename.
    """
    corpus: list[str] = []
    marked: dict[str, str] = {}
    unmatched: list[tuple[str, int, str]] = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        corpus.append(rel)
        source = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in header_lines(source):
            if not MARKER_CANDIDATE_RE.match(line):
                continue
            spelling = declared_spelling(line, spellings)
            if spelling is None:
                unmatched.append((rel, lineno, line.strip()))
            else:
                marked.setdefault(rel, spelling)
    return Scan(tuple(corpus), MappingProxyType(marked), tuple(unmatched))


def violations(
    root: Path = GRAPH_SCRIPTS,
    *,
    spellings: tuple[str, ...] = MARKER_SPELLINGS,
    unmarked: frozenset[str] = UNMARKED_SCRIPTS,
    price_bearing: frozenset[str] = PRICE_BEARING_SCRIPTS,
) -> list[str]:
    """Every way the declared contract fails to hold for *root*.

    Returns ALL violations — a guard that reports only the first sends the next
    reader round the loop once per file.

    The declarations default to THE contract; they are parameters so that each
    violation can be produced and asserted in a test without editing the real
    corpus (#4830 review round 1: the gate itself was otherwise unexercised, and
    a mutated ``violations()`` returning ``[]`` passed the whole suite).
    """
    result = scan(root, spellings)
    problems: list[str] = []

    # (a) fail-closed: every provenance marker present is a DECLARED spelling.
    for name, lineno, text in result.unmatched:
        problems.append(
            f"UNRECOGNISED MARKER {name}:{lineno}: {text!r} is not in "
            f"MARKER_SPELLINGS — a marker spelling nobody declared is refused, "
            f"not counted (#4830)."
        )

    # The corpus is a DECLARED PARTITION: marked ∪ UNMARKED_SCRIPTS == corpus,
    # disjoint. Both directions, so a stale declaration cannot outlive its file
    # and a new one cannot arrive unclassified.
    corpus = set(result.corpus)
    if len(unmarked) > UNMARKED_CEILING:
        problems.append(
            f"RESIDUE GREW {len(unmarked)} > {UNMARKED_CEILING}: the "
            f"markerless declaration is a ratchet — it may only shrink as the "
            f"retrofit lands. Mark the file, or raise UNMARKED_CEILING in its "
            f"own deliberate diff (#4830)."
        )
    for name in result.corpus:
        if name not in result.marked and name not in unmarked:
            problems.append(
                f"UNCLASSIFIED {name}: carries no declared marker and is not in "
                f"UNMARKED_SCRIPTS — mark it, or declare it as markerless "
                f"residue (#4830)."
            )
    for name in sorted(unmarked):
        if name in result.marked:
            problems.append(
                f"STALE DECLARATION {name}: declared markerless but carries "
                f"{result.marked[name]!r} — remove it from UNMARKED_SCRIPTS so "
                f"the residue stays counted (#4830)."
            )
        elif name not in corpus:
            problems.append(
                f"STALE DECLARATION {name}: in UNMARKED_SCRIPTS but not in the "
                f"corpus — drop it (#4830)."
            )

    # The price-bearing declaration must EQUAL what the trigger detects, so a
    # new price-naming script cannot be quietly left out of (b).
    detected = {
        path.relative_to(root).as_posix()
        for path in sorted(root.rglob("*.py"))
        if "__pycache__" not in path.parts
        and names_a_price(path.read_text(encoding="utf-8", errors="replace"))
    }
    for name in sorted(detected - set(price_bearing)):
        problems.append(
            f"UNDECLARED PRICE SCRIPT {name}: names a price of this product but "
            f"is not in PRICE_BEARING_SCRIPTS — declare it so (b) covers it "
            f"(#4830)."
        )
    for name in sorted(set(price_bearing) - detected):
        problems.append(
            f"STALE PRICE DECLARATION {name}: declared price-bearing but no "
            f"product price is detected — re-derive the declaration (#4830)."
        )

    # (b) a price-bearing script carries a marker AND names the canonical source.
    for name in sorted(price_bearing):
        if name not in corpus:
            problems.append(
                f"MISSING PRICE SCRIPT {name}: declared price-bearing but not "
                f"in the corpus (#4830)."
            )
            continue
        path = root / name
        source = path.read_text(encoding="utf-8", errors="replace")
        if name not in result.marked:
            problems.append(
                f"PRICE SCRIPT WITHOUT MARKER {name}: names a price of this "
                f"product and carries no declared provenance marker (#4830)."
            )
        if not names_canonical_source(source):
            problems.append(
                f"PRICE SCRIPT WITHOUT CANONICAL SOURCE {name}: names a price of "
                f"this product and does not name {CANONICAL_PRICE_SOURCE} — a "
                f"stale tier list reads as ours with nothing to correct it "
                f"(#4830)."
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    """Check the declared contract and report every violation.

    No ``--check`` flag: the tool has exactly one job, so an invocation without
    the flag cannot silently skip the check it exists to perform.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--graph-scripts",
        default=str(GRAPH_SCRIPTS),
        help="the directory to check (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    root = Path(args.graph_scripts)
    if not root.is_dir():
        print(f"graph-script-provenance: no such directory: {root}", file=sys.stderr)
        return 2
    problems = violations(root)
    if problems:
        for problem in problems:
            print(f"FAIL {problem}")
        print(
            f"\n{len(problems)} violation(s) of the declared graph-scripts "
            f"provenance contract (#4830)."
        )
        return 1
    checked = scan(root)
    print(
        f"OK — {len(checked.marked)} marked, {len(checked.unmarked)} declared "
        f"markerless (ceiling {UNMARKED_CEILING}), "
        f"{len(PRICE_BEARING_SCRIPTS)} price-bearing "
        f"({CANONICAL_PRICE_SOURCE})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
